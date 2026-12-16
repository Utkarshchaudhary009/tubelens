from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

import httpx
import numpy as np
from fastapi import APIRouter, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..errors import APIError, is_public_url
from ..http import get_client
from ..service import SearchService
from .audio import AUDIO_CONTENT_TYPES, WordTiming, encode_audio, parse_range_header
from .engine import SynthesizedAudio, TTSService, normalize_supported_lang
from .text_pipeline import (
    ScriptDocument,
    SentenceSegment,
    WordSpan,
    build_script,
    extract_pdf_details,
    extract_text_from_bytes,
    tokenize_words,
)
from .voices import VoiceInfo

AudioFmt = Literal["wav", "opus", "mp3", "pcm"]
_INGEST_TIMEOUT = httpx.Timeout(25.0, connect=8.0)
_MAX_BOOK_BYTES = 16 * 1024 * 1024
_SUPPORTED_BOOK_FORMATS = ("epub", "txt", "html", "htm", "xhtml", "pdf")


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    voice: str = "af_heart"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    lang: str = "auto"
    format: AudioFmt = "wav"


class ScriptCreateRequest(BaseModel):
    text: str | None = Field(default=None, max_length=400_000)
    work_id: str | None = None
    asset_index: int | None = Field(default=None, ge=0)
    title: str | None = Field(default=None, max_length=200)
    language: str = "auto"
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)


class ExtractRequest(BaseModel):
    work_id: str
    asset_index: int | None = Field(default=None, ge=0)
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)


class ExtractResponse(BaseModel):
    work_id: str
    title: str
    format: str
    language: str
    total_pages: int | None = None
    pages_extracted: int | None = None
    chapters: list[str] = Field(default_factory=list)
    characters: int
    text: str


class SwitchRequest(BaseModel):
    script_id: str | None = None
    text: str | None = Field(default=None, max_length=2000)
    sentence_index: int = Field(default=0, ge=0)
    word_index: int = Field(default=0, ge=0)
    old_voice: str | None = None
    new_voice: str = "bm_george"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    lang: str = "auto"
    format: AudioFmt = "wav"
    crossfade_ms: int = Field(default=60, ge=0, le=300)


class SwitchResponse(BaseModel):
    script_id: str | None = None
    sentence_index: int
    word_index: int
    remaining_text: str
    old_voice: str | None = None
    new_voice: str
    lang: str
    format: str
    duration_ms: int
    cache_hit: bool
    audio_url: str | None = None
    timings: list[WordTiming]


class TimingsResponse(BaseModel):
    script_id: str
    sentence_index: int
    from_word: int
    voice: str
    lang: str
    duration_ms: int
    pause_after_ms: int = 160
    cache_hit: bool
    timings: list[WordTiming]


def _get_tts(request: Request) -> TTSService:
    tts: TTSService | None = getattr(request.app.state, "tts", None)
    if tts is None:
        raise APIError(503, "tts_unavailable", "TTS service is disabled")
    return tts


def _audio_response(
    request: Request,
    seg: SynthesizedAudio,
    *,
    cache_control: str = "public, max-age=3600",
    extra_headers: dict[str, str] | None = None,
) -> Response:
    total = len(seg.audio_bytes)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": cache_control,
        "X-Audio-Duration-Ms": str(seg.duration_ms),
        "X-Audio-Sample-Rate": str(seg.sample_rate),
        "X-Voice-Id": seg.voice,
        "X-TTS-Lang": seg.lang,
        "X-Cache-Hit": "1" if seg.cache_hit else "0",
    }
    if extra_headers:
        headers.update(extra_headers)

    range_header = request.headers.get("range")
    if range_header:
        byte_range = parse_range_header(range_header, total)
        if byte_range is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total}"},
            )
        headers["Content-Range"] = f"bytes {byte_range.start}-{byte_range.end}/{total}"
        headers["Content-Length"] = str(byte_range.end - byte_range.start + 1)
        return Response(
            content=seg.audio_bytes[byte_range.start : byte_range.end + 1],
            status_code=206,
            media_type=seg.content_type,
            headers=headers,
        )

    headers["Content-Length"] = str(total)
    return Response(
        content=seg.audio_bytes,
        status_code=200,
        media_type=seg.content_type,
        headers=headers,
    )


def _require_script(tts: TTSService, script_id: str) -> ScriptDocument:
    doc = tts.scripts.get(script_id)
    if doc is None:
        raise APIError(
            404,
            "script_not_found",
            f"unknown script {script_id!r}",
            "create a script first via POST /api/v1/tts/scripts",
        )
    return doc


def _require_sentence(doc: ScriptDocument, sentence_index: int) -> SentenceSegment:
    if sentence_index < 0 or sentence_index >= len(doc.sentences):
        raise APIError(
            404,
            "sentence_not_found",
            f"sentence_index {sentence_index} out of range",
            f"valid indexes: 0..{max(0, len(doc.sentences) - 1)}",
        )
    return doc.sentences[sentence_index]


async def _synthesize_catch(coro: Any) -> SynthesizedAudio:
    try:
        return await coro
    except ValueError as exc:
        raise APIError(400, "invalid_tts_request", str(exc)) from exc
    except FileNotFoundError as exc:
        raise APIError(
            503,
            "tts_model_missing",
            str(exc),
            "Kokoro: set BOOKAPI_TTS_MODEL_PATH or BOOKAPI_TTS_AUTO_DOWNLOAD=1; "
            "Caramel-2: install pybookapi/requirements-caramel.txt and set BOOKAPI_TTS_CARAMEL_DIR",
        ) from exc
    except RuntimeError as exc:
        raise APIError(500, "tts_encoding_error", str(exc)) from exc


async def _fetch_book_asset_bytes(
    request: Request,
    *,
    work_id: str,
    asset_index: int | None,
) -> tuple[bytes, str, str, str]:
    service: SearchService | None = getattr(request.app.state, "service", None)
    if service is None:
        raise APIError(503, "search_unavailable", "book search service is unavailable")
    try:
        work = await service.detail(work_id)
    except ValueError as exc:
        raise APIError(400, "invalid_work_id", str(exc)) from exc
    except KeyError as exc:
        raise APIError(
            400,
            "unknown_source",
            f"unknown source {exc.args[0]!r}",
            f"available sources: {', '.join(service.by_id)}",
        ) from exc
    if work is None:
        raise APIError(404, "not_found", f"no work found for {work_id}")
    if not work.assets:
        raise APIError(404, "asset_not_found", f"{work_id} has no downloadable assets")

    chosen_idx = asset_index
    if chosen_idx is None:
        for fmt in _SUPPORTED_BOOK_FORMATS:
            for idx, asset in enumerate(work.assets):
                if asset.format.lower() == fmt:
                    chosen_idx = idx
                    break
            if chosen_idx is not None:
                break
        if chosen_idx is None:
            raise APIError(
                400,
                "unsupported_book_format",
                f"{work_id} has no txt, html, epub, or pdf asset for TTS",
                "pass raw text or pick a work with a text/epub/pdf asset",
            )
    if chosen_idx >= len(work.assets):
        raise APIError(
            404,
            "asset_not_found",
            f"{work_id} has no asset at index {chosen_idx}",
            f"valid indexes: 0..{len(work.assets) - 1}",
        )

    asset = work.assets[chosen_idx]
    if asset.format.lower() not in _SUPPORTED_BOOK_FORMATS:
        raise APIError(
            400,
            "unsupported_book_format",
            f"asset format {asset.format!r} is not supported for TTS",
            "supported formats: txt, html, epub, pdf",
        )
    if not is_public_url(asset.url):
        raise APIError(400, "unsafe_asset_url", "asset URL is not a public http(s) URL")

    client = get_client()
    try:
        resp = await client.get(asset.url, timeout=_INGEST_TIMEOUT)
    except httpx.HTTPError as exc:
        raise APIError(
            502,
            "upstream_error",
            f"failed to download book asset: {type(exc).__name__}: {exc}",
            "retry or paste text directly",
        ) from exc
    if resp.url and not is_public_url(str(resp.url)):
        raise APIError(400, "unsafe_asset_url", "asset redirected to a non-public URL")
    if resp.status_code >= 400:
        raise APIError(
            502,
            "upstream_error",
            f"upstream returned HTTP {resp.status_code}",
            "open the work source page or paste text directly",
        )
    return resp.content[:_MAX_BOOK_BYTES], asset.format.lower(), work.title, (work.language or "auto")


def _extract_readable_book(
    raw: bytes,
    fmt: str,
    *,
    page_start: int | None = None,
    page_end: int | None = None,
) -> tuple[str, int | None, int | None, str | None, list[str]]:
    if page_start is not None and page_end is not None and page_end < page_start:
        raise APIError(400, "invalid_request", "page_end must be >= page_start")
    try:
        if fmt == "pdf":
            pdf = extract_pdf_details(raw, page_start=page_start, page_end=page_end)
            return pdf.text, pdf.total_pages, pdf.pages_extracted, pdf.title, pdf.chapters
        text = extract_text_from_bytes(raw, fmt, page_start=page_start, page_end=page_end)
        return text, None, None, None, []
    except ValueError as exc:
        raise APIError(400, "book_extract_error", str(exc)) from exc


async def _fetch_book_text(
    request: Request,
    *,
    work_id: str,
    asset_index: int | None,
    page_start: int | None = None,
    page_end: int | None = None,
) -> tuple[str, str, str]:
    raw, fmt, title, lang = await _fetch_book_asset_bytes(
        request, work_id=work_id, asset_index=asset_index
    )
    text, _, _, pdf_title, _ = _extract_readable_book(
        raw, fmt, page_start=page_start, page_end=page_end
    )
    return text, (title or pdf_title or "Untitled"), lang


def create_tts_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/tts", tags=["tts"])

    @router.get("/health")
    async def tts_health(request: Request) -> dict[str, Any]:
        tts = _get_tts(request)
        engines = tts.engines()
        return {
            "status": "ok",
            "engine": "kokoro-onnx",
            "engines": engines,
            "ready": tts.ready,
            "voices": len(tts.voices()),
            "cache_entries": len(tts.cache),
            "cache_bytes": tts.cache.total_bytes,
            "scripts": len(tts.scripts),
        }

    @router.get("/voices", response_model=list[VoiceInfo])
    async def list_voices(
        request: Request,
        lang: str | None = Query(None, description="Filter by language, e.g. en-us, en-gb, es"),
        gender: str | None = Query(None, description="Filter by gender: female or male"),
        q: str | None = Query(None, description="Search voice id, name, or language"),
    ) -> list[VoiceInfo]:
        tts = _get_tts(request)
        return tts.voices(lang=lang, gender=gender, q=q)

    @router.get("/voices/{voice_id}", response_model=VoiceInfo)
    async def get_voice(request: Request, voice_id: str) -> VoiceInfo:
        tts = _get_tts(request)
        info = tts.get_voice(voice_id)
        if info is None:
            raise APIError(
                404,
                "unknown_voice",
                f"unknown voice {voice_id!r}",
                "list available voices via GET /api/v1/tts/voices",
            )
        return info

    @router.get("/voices/{voice_id}/preview")
    async def preview_voice(
        request: Request,
        voice_id: str,
        text: Annotated[str | None, Query(max_length=500)] = None,
        lang: Annotated[str, Query()] = "auto",
        speed: Annotated[float, Query(ge=0.5, le=2.0)] = 1.0,
        format: Annotated[AudioFmt, Query()] = "wav",
    ) -> Response:
        tts = _get_tts(request)
        seg = await _synthesize_catch(
            tts.preview_voice(voice_id, text=text, lang=lang, speed=speed, fmt=format)
        )
        return _audio_response(request, seg, cache_control="public, max-age=86400")

    @router.post("/speak")
    async def speak(request: Request, payload: SpeakRequest) -> Response:
        tts = _get_tts(request)
        seg = await _synthesize_catch(
            tts.synthesize(
                payload.text,
                voice=payload.voice,
                speed=payload.speed,
                lang=payload.lang,
                fmt=payload.format,
            )
        )
        return _audio_response(
            request,
            seg,
            extra_headers={
                "X-Word-Timings": json.dumps([t.model_dump() for t in seg.timings]),
            },
        )

    @router.post("/extract", response_model=ExtractResponse)
    async def extract_book_text(request: Request, payload: ExtractRequest) -> ExtractResponse:
        raw, fmt, title, lang = await _fetch_book_asset_bytes(
            request, work_id=payload.work_id, asset_index=payload.asset_index
        )
        text, total_pages, pages_extracted, pdf_title, chapters = _extract_readable_book(
            raw, fmt, page_start=payload.page_start, page_end=payload.page_end
        )
        return ExtractResponse(
            work_id=payload.work_id,
            title=title or pdf_title or "Untitled",
            format=fmt,
            language=lang,
            total_pages=total_pages,
            pages_extracted=pages_extracted,
            chapters=chapters,
            characters=len(text),
            text=text,
        )

    @router.post("/scripts", response_model=ScriptDocument)
    async def create_script(request: Request, payload: ScriptCreateRequest) -> ScriptDocument:
        tts = _get_tts(request)
        title = payload.title
        language = payload.language
        text = payload.text
        if text is None or not text.strip():
            if not payload.work_id:
                raise APIError(
                    400,
                    "invalid_request",
                    "provide either text or work_id",
                    "send non-empty text or a valid pybookapi work_id",
                )
            text, work_title, work_lang = await _fetch_book_text(
                request,
                work_id=payload.work_id,
                asset_index=payload.asset_index,
                page_start=payload.page_start,
                page_end=payload.page_end,
            )
            title = title or work_title
            if language == "auto" and work_lang:
                language = normalize_supported_lang(work_lang)
        try:
            doc = build_script(
                text,
                title=title or "Untitled",
                language=language,
                work_id=payload.work_id,
            )
        except ValueError as exc:
            raise APIError(400, "invalid_request", str(exc)) from exc
        return tts.scripts.put(doc)

    @router.post("/scripts/upload", response_model=ScriptDocument)
    async def upload_script_file(
        request: Request,
        filename: str = Query("book.pdf", min_length=1, max_length=200),
        title: str | None = Query(None, max_length=200),
        language: str = Query("auto"),
        page_start: int | None = Query(None, ge=1),
        page_end: int | None = Query(None, ge=1),
    ) -> ScriptDocument:
        tts = _get_tts(request)
        raw = await request.body()
        if not raw:
            raise APIError(400, "invalid_request", "uploaded file body is empty")
        if len(raw) > _MAX_BOOK_BYTES:
            raise APIError(
                413,
                "file_too_large",
                f"uploaded file exceeds {_MAX_BOOK_BYTES // (1024 * 1024)} MB limit",
                "use page_start/page_end or split the PDF into smaller sections",
            )
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in _SUPPORTED_BOOK_FORMATS:
            raise APIError(
                400,
                "unsupported_book_format",
                f"file extension {ext!r} is not supported",
                "supported extensions: txt, html, epub, pdf",
            )
        text, _, _, pdf_title, _ = _extract_readable_book(
            raw, ext, page_start=page_start, page_end=page_end
        )
        stem = filename.rsplit(".", 1)[0].strip() or "Uploaded Book"
        try:
            doc = build_script(
                text,
                title=title or pdf_title or stem,
                language=language,
            )
        except ValueError as exc:
            raise APIError(400, "invalid_request", str(exc)) from exc
        return tts.scripts.put(doc)

    @router.get("/scripts/{script_id}", response_model=ScriptDocument)
    async def get_script(request: Request, script_id: str) -> ScriptDocument:
        tts = _get_tts(request)
        return _require_script(tts, script_id)

    @router.get(
        "/scripts/{script_id}/sentences/{sentence_index}",
        response_model=SentenceSegment,
    )
    async def get_sentence(
        request: Request, script_id: str, sentence_index: int
    ) -> SentenceSegment:
        tts = _get_tts(request)
        doc = _require_script(tts, script_id)
        return _require_sentence(doc, sentence_index)

    @router.get(
        "/scripts/{script_id}/sentences/{sentence_index}/timings",
        response_model=TimingsResponse,
    )
    async def sentence_timings(
        request: Request,
        script_id: str,
        sentence_index: int,
        voice: str = Query("af_heart"),
        speed: float = Query(1.0, ge=0.5, le=2.0),
        lang: str = Query("auto"),
        from_word: int = Query(0, ge=0),
    ) -> TimingsResponse:
        tts = _get_tts(request)
        doc = _require_script(tts, script_id)
        sent = _require_sentence(doc, sentence_index)
        eff_lang = doc.language if lang == "auto" and doc.language != "auto" else lang
        seg = await _synthesize_catch(
            tts.synthesize_from_word(
                sent.words,
                from_word=from_word,
                voice=voice,
                speed=speed,
                lang=eff_lang,
                fmt="wav",
            )
        )
        return TimingsResponse(
            script_id=script_id,
            sentence_index=sentence_index,
            from_word=from_word,
            voice=seg.voice,
            lang=seg.lang,
            duration_ms=seg.duration_ms,
            pause_after_ms=sent.pause_after_ms,
            cache_hit=seg.cache_hit,
            timings=seg.timings,
        )

    @router.get("/scripts/{script_id}/sentences/{sentence_index}/audio")
    async def sentence_audio(
        request: Request,
        script_id: str,
        sentence_index: int,
        voice: Annotated[str, Query()] = "af_heart",
        speed: Annotated[float, Query(ge=0.5, le=2.0)] = 1.0,
        lang: Annotated[str, Query()] = "auto",
        format: Annotated[AudioFmt, Query()] = "wav",
        from_word: Annotated[int, Query(ge=0)] = 0,
    ) -> Response:
        tts = _get_tts(request)
        doc = _require_script(tts, script_id)
        sent = _require_sentence(doc, sentence_index)
        eff_lang = doc.language if lang == "auto" and doc.language != "auto" else lang
        seg = await _synthesize_catch(
            tts.synthesize_from_word(
                sent.words,
                from_word=from_word,
                voice=voice,
                speed=speed,
                lang=eff_lang,
                fmt=format,
            )
        )
        return _audio_response(
            request,
            seg,
            extra_headers={
                "X-From-Word": str(from_word),
                "X-Pause-After-Ms": str(sent.pause_after_ms),
            },
        )

    @router.post("/switch", response_model=SwitchResponse)
    async def switch_voice(request: Request, payload: SwitchRequest) -> SwitchResponse:
        tts = _get_tts(request)
        words: list[WordSpan]
        eff_lang = payload.lang
        audio_url: str | None = None
        if payload.script_id:
            doc = _require_script(tts, payload.script_id)
            sent = _require_sentence(doc, payload.sentence_index)
            words = sent.words
            if eff_lang == "auto" and doc.language != "auto":
                eff_lang = doc.language
            audio_url = (
                f"/api/v1/tts/scripts/{payload.script_id}/sentences/{payload.sentence_index}"
                f"/audio?voice={payload.new_voice}&speed={payload.speed}"
                f"&lang={eff_lang}&format={payload.format}&from_word={payload.word_index}"
            )
        elif payload.text and payload.text.strip():
            words = tokenize_words(payload.text.strip())
        else:
            raise APIError(
                400,
                "invalid_request",
                "provide either script_id or text",
                "supply a script_id from POST /api/v1/tts/scripts or inline text",
            )

        seg = await _synthesize_catch(
            tts.synthesize_from_word(
                words,
                from_word=payload.word_index,
                voice=payload.new_voice,
                speed=payload.speed,
                lang=eff_lang,
                fmt=payload.format,
            )
        )
        remaining_text = " ".join(w.text for w in words[payload.word_index :])
        return SwitchResponse(
            script_id=payload.script_id,
            sentence_index=payload.sentence_index,
            word_index=payload.word_index,
            remaining_text=remaining_text,
            old_voice=payload.old_voice,
            new_voice=seg.voice,
            lang=seg.lang,
            format=seg.fmt,
            duration_ms=seg.duration_ms,
            cache_hit=seg.cache_hit,
            audio_url=audio_url,
            timings=seg.timings,
        )

    @router.post("/switch/audio")
    async def switch_audio(request: Request, payload: SwitchRequest) -> Response:
        tts = _get_tts(request)
        old_voice = payload.old_voice or tts.default_voice
        eff_lang = payload.lang
        if payload.script_id:
            doc = _require_script(tts, payload.script_id)
            sent = _require_sentence(doc, payload.sentence_index)
            words = sent.words
            if eff_lang == "auto" and doc.language != "auto":
                eff_lang = doc.language
        elif payload.text and payload.text.strip():
            words = tokenize_words(payload.text.strip())
        else:
            raise APIError(400, "invalid_request", "provide either script_id or text")

        seg, switched_at_ms = await _synthesize_catch(
            tts.splice_mid_sentence(
                words,
                split_word=payload.word_index,
                old_voice=old_voice,
                new_voice=payload.new_voice,
                speed=payload.speed,
                lang=eff_lang,
                fmt=payload.format,
                crossfade_ms=payload.crossfade_ms,
            )
        )
        return _audio_response(
            request,
            seg,
            extra_headers={
                "X-Switched-At-Ms": str(switched_at_ms),
                "X-Word-Index": str(payload.word_index),
            },
        )

    @router.get("/scripts/{script_id}/stream")
    async def stream_script(
        request: Request,
        script_id: str,
        voice: str = Query("af_heart"),
        start_sentence: int = Query(0, ge=0),
        end_sentence: int | None = Query(None, ge=0),
        speed: float = Query(1.0, ge=0.5, le=2.0),
        lang: str = Query("auto"),
        format: Literal["ndjson", "wav", "pcm", "mp3"] = Query("ndjson"),
    ) -> StreamingResponse:
        tts = _get_tts(request)
        doc = _require_script(tts, script_id)
        if start_sentence >= len(doc.sentences):
            raise APIError(
                404,
                "sentence_not_found",
                f"start_sentence {start_sentence} out of range",
            )
        stop_idx = (
            min(len(doc.sentences), end_sentence + 1)
            if end_sentence is not None
            else len(doc.sentences)
        )
        if stop_idx <= start_sentence:
            raise APIError(400, "invalid_request", "end_sentence must be >= start_sentence")

        eff_lang = doc.language if lang == "auto" and doc.language != "auto" else lang

        # Validate voice eagerly before starting the stream
        if voice not in tts.backend.available_voice_ids():
            raise APIError(400, "invalid_tts_request", f"unknown voice {voice!r}")

        if format == "wav":
            # Synthesize bounded slice and return concatenated WAV stream
            pcms: list[np.ndarray] = []
            sr = 24000
            for idx in range(start_sentence, stop_idx):
                sent = doc.sentences[idx]
                seg = await _synthesize_catch(
                    tts.synthesize_from_word(
                        sent.words, from_word=0, voice=voice, speed=speed, lang=eff_lang, fmt="pcm"
                    )
                )
                sr = seg.sample_rate
                pcms.append(seg.pcm)
                if idx + 1 < stop_idx:
                    pause_s = max(0.05, sent.pause_after_ms / 1000.0)
                    pcms.append(np.zeros(int(sr * pause_s), dtype=np.float32))
            merged = np.concatenate(pcms) if pcms else np.zeros(0, dtype=np.float32)
            wav_bytes, ctype = encode_audio(merged, sample_rate=sr, fmt="wav")
            return StreamingResponse(
                iter([wav_bytes]),
                media_type=ctype,
                headers={"X-Voice-Id": voice, "Cache-Control": "no-store"},
            )

        async def _iter_chunks() -> AsyncIterator[bytes]:
            for idx in range(start_sentence, stop_idx):
                if await request.is_disconnected():
                    break
                sent = doc.sentences[idx]
                seg_fmt = "wav" if format == "ndjson" else format
                seg = await tts.synthesize_from_word(
                    sent.words,
                    from_word=0,
                    voice=voice,
                    speed=speed,
                    lang=eff_lang,
                    fmt=seg_fmt,
                )
                if format == "ndjson":
                    line = json.dumps(
                        {
                            "sentence_index": idx,
                            "voice": seg.voice,
                            "lang": seg.lang,
                            "duration_ms": seg.duration_ms,
                            "pause_after_ms": sent.pause_after_ms,
                            "sample_rate": seg.sample_rate,
                            "format": seg.fmt,
                            "cache_hit": seg.cache_hit,
                            "timings": [t.model_dump() for t in seg.timings],
                            "audio_base64": base64.b64encode(seg.audio_bytes).decode("ascii"),
                        }
                    )
                    yield (line + "\n").encode("utf-8")
                else:
                    yield seg.audio_bytes

        media = (
            "application/x-ndjson"
            if format == "ndjson"
            else AUDIO_CONTENT_TYPES[format]
        )
        return StreamingResponse(
            _iter_chunks(),
            media_type=media,
            headers={"Cache-Control": "no-store", "X-Voice-Id": voice},
        )

    @router.websocket("/live")
    async def live_stream(websocket: WebSocket) -> None:
        """Bidirectional live streaming with real-time mid-sentence voice switching."""
        await websocket.accept()
        tts: TTSService | None = getattr(websocket.app.state, "tts", None)
        if tts is None:
            await websocket.send_json({"type": "error", "code": "tts_unavailable"})
            await websocket.close(code=1011)
            return

        stream_task: asyncio.Task[None] | None = None

        async def _stop_stream() -> None:
            nonlocal stream_task
            if stream_task is not None and not stream_task.done():
                stream_task.cancel()
                try:
                    await stream_task
                except asyncio.CancelledError:
                    pass
            stream_task = None

        async def _run_stream(
            *,
            sentences: list[SentenceSegment],
            start_sentence: int,
            start_word: int,
            voice: str,
            speed: float,
            lang: str,
            fmt: str,
            switched: bool,
        ) -> None:
            for idx in range(start_sentence, len(sentences)):
                sent = sentences[idx]
                from_word = start_word if idx == start_sentence else 0
                seg = await tts.synthesize_from_word(
                    sent.words,
                    from_word=from_word,
                    voice=voice,
                    speed=speed,
                    lang=lang,
                    fmt=fmt,
                )
                await websocket.send_json(
                    {
                        "type": "chunk_meta",
                        "sentence_index": idx,
                        "from_word": from_word,
                        "voice": seg.voice,
                        "lang": seg.lang,
                        "duration_ms": seg.duration_ms,
                        "pause_after_ms": sent.pause_after_ms,
                        "sample_rate": seg.sample_rate,
                        "format": seg.fmt,
                        "switched": switched and idx == start_sentence,
                        "timings": [t.model_dump() for t in seg.timings],
                    }
                )
                await websocket.send_bytes(seg.audio_bytes)
            await websocket.send_json({"type": "done"})

        active_sentences: list[SentenceSegment] = []
        active_lang = "auto"
        active_speed = 1.0
        active_fmt = "wav"

        try:
            while True:
                msg = await websocket.receive_json()
                mtype = msg.get("type")
                if mtype == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue

                if mtype in {"start", "switch_voice"}:
                    await _stop_stream()
                    voice = str(msg.get("voice") or tts.default_voice)
                    active_speed = float(msg.get("speed", active_speed))
                    active_fmt = str(msg.get("format", active_fmt)).lower()
                    req_lang = str(msg.get("lang", active_lang))

                    if msg.get("script_id"):
                        doc = tts.scripts.get(str(msg["script_id"]))
                        if doc is None:
                            await websocket.send_json(
                                {"type": "error", "code": "script_not_found"}
                            )
                            continue
                        active_sentences = doc.sentences
                        if req_lang == "auto" and doc.language != "auto":
                            req_lang = doc.language
                    elif msg.get("text"):
                        doc = build_script(str(msg["text"]), language=req_lang)
                        active_sentences = doc.sentences
                    elif not active_sentences:
                        await websocket.send_json(
                            {"type": "error", "code": "no_script"}
                        )
                        continue

                    active_lang = req_lang
                    s_idx = int(msg.get("sentence_index", 0))
                    w_idx = int(msg.get("word_index", msg.get("from_word", 0)))
                    if s_idx < 0 or s_idx >= len(active_sentences):
                        await websocket.send_json(
                            {"type": "error", "code": "sentence_not_found"}
                        )
                        continue

                    async def _safe_run(
                        _sents: list[SentenceSegment] = active_sentences,
                        _s_idx: int = s_idx,
                        _w_idx: int = w_idx,
                        _voice: str = voice,
                        _speed: float = active_speed,
                        _lang: str = active_lang,
                        _fmt: str = active_fmt,
                        _switched: bool = (mtype == "switch_voice"),
                    ) -> None:
                        try:
                            await _run_stream(
                                sentences=_sents,
                                start_sentence=_s_idx,
                                start_word=_w_idx,
                                voice=_voice,
                                speed=_speed,
                                lang=_lang,
                                fmt=_fmt,
                                switched=_switched,
                            )
                        except asyncio.CancelledError:
                            raise
                        except (ValueError, FileNotFoundError, RuntimeError) as exc:
                            await websocket.send_json(
                                {"type": "error", "code": "tts_error", "message": str(exc)}
                            )

                    stream_task = asyncio.create_task(_safe_run())
                elif mtype == "stop":
                    await _stop_stream()
                    await websocket.send_json({"type": "stopped"})
                else:
                    await websocket.send_json(
                        {"type": "error", "code": "unknown_message_type"}
                    )
        except WebSocketDisconnect:
            await _stop_stream()
        finally:
            await _stop_stream()

    return router
