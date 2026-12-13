from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.connectors.base import Connector
from app.main import create_app
from app.models import Asset, Kind, Work
from app.tts import (
    CANONICAL_VOICE_IDS,
    SegmentCache,
    TTSService,
    build_script,
    extract_text_from_bytes,
    resolve_lang,
)
from app.tts.audio import (
    align_word_timings,
    crossfade_pcm,
    estimate_word_timings,
    normalize_pcm,
    parse_range_header,
    slice_pcm_at_ms,
)


class FakeKokoroBackend:
    """Fast deterministic backend exposing all 54 canonical Kokoro voices."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, float, str]] = []
        self._ready = True

    @property
    def ready(self) -> bool:
        return self._ready

    def available_voice_ids(self) -> list[str]:
        return list(CANONICAL_VOICE_IDS)

    async def ensure_ready(self) -> None:
        self._ready = True

    async def synthesize_pcm(
        self,
        text: str,
        *,
        voice: str,
        speed: float,
        lang: str,
    ) -> tuple[np.ndarray, int]:
        self.calls.append((text, voice, speed, lang))
        sr = 24000
        # Duration scales with word count; frequency distinguishes voices cleanly
        n_words = max(1, len(text.split()))
        dur = max(0.25, min(3.0, n_words * 0.12 / speed))
        n_samples = int(sr * dur)
        freq = 220.0 + (CANONICAL_VOICE_IDS.index(voice) * 7.0)
        t = np.arange(n_samples, dtype=np.float32) / sr
        pcm = 0.2 * np.sin(2.0 * np.pi * freq * t)
        return normalize_pcm(pcm), sr


class FakeBookConnector(Connector):
    id = "fakebook"
    kinds = (Kind.book,)
    description = "fake book connector"

    def __init__(self, works: list[Work]) -> None:
        super().__init__(None)  # type: ignore[arg-type]
        self.works = works

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        return self.works[:limit]

    async def detail(self, external_id: str) -> Work | None:
        for work in self.works:
            if work.id == f"{self.id}:{external_id}":
                return work
        return None


def _make_test_app() -> tuple[object, FakeKokoroBackend]:
    backend = FakeKokoroBackend()
    tts = TTSService(backend=backend)
    works = [
        Work(
            id="fakebook:42",
            source="fakebook",
            kind=Kind.book,
            title="The Midnight Library",
            language="en",
            assets=[Asset(format="txt", url="https://example.invalid/book.txt")],
        )
    ]
    app = create_app(connectors=[FakeBookConnector(works)], tts_service=tts)
    return app, backend


async def _call(app, method: str, url: str, **kwargs):  # type: ignore[no-untyped-def]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, url, **kwargs)


def test_voice_catalog_and_filtering() -> None:
    app, _ = _make_test_app()
    with TestClient(app) as client:  # type: ignore[arg-type]
        res = client.get("/api/v1/tts/voices")
        assert res.status_code == 200
        voices = res.json()
        assert len(voices) == 54
        assert {v["id"] for v in voices} == set(CANONICAL_VOICE_IDS)

        uk = client.get("/api/v1/tts/voices", params={"lang": "en-gb"}).json()
        assert len(uk) == 8
        assert all(v["language"] == "en-gb" for v in uk)

        female_ja = client.get(
            "/api/v1/tts/voices", params={"lang": "ja", "gender": "female"}
        ).json()
        assert len(female_ja) == 4

        single = client.get("/api/v1/tts/voices/bm_george")
        assert single.status_code == 200
        assert single.json()["name"] == "George"

        missing = client.get("/api/v1/tts/voices/not_a_voice")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "unknown_voice"


def test_text_pipeline_chapters_words_and_formats() -> None:
    raw = (
        "Chapter 1\n\n"
        "Mr. Holmes waited by the window. It was midnight!\n\n"
        "Chapter 2\n\n"
        "Dr. Watson opened the door; the rain poured outside."
    )
    doc = build_script(raw, title="Mystery")
    assert len(doc.chapters) == 2
    assert len(doc.sentences) == 3
    assert doc.sentences[0].words[0].text == "Mr."
    assert doc.sentences[0].words[1].text == "Holmes"

    # Gutenberg boilerplate stripping
    gutenberg = (
        "Header noise\n*** START OF THE PROJECT GUTENBERG EBOOK DEMO ***\n"
        "Real text here.\n*** END OF THE PROJECT GUTENBERG EBOOK DEMO ***\nFooter noise"
    )
    assert extract_text_from_bytes(gutenberg.encode(), "txt") == "Real text here."

    # HTML extraction
    html = b"<html><body><nav>Menu</nav><p>Hello world.</p><script>x=1</script></body></html>"
    assert extract_text_from_bytes(html, "html") == "Hello world."

    # EPUB extraction
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr("OEBPS/ch1.xhtml", "<html><body><p>Chapter One text.</p></body></html>")
    assert extract_text_from_bytes(buf.getvalue(), "epub") == "Chapter One text."


def test_audio_helpers_timings_crossfade_and_ranges() -> None:
    a = np.ones(2400, dtype=np.float32) * 0.5
    b = np.ones(2400, dtype=np.float32) * -0.5
    joined = crossfade_pcm(a, b, sample_rate=24000, fade_ms=50)
    assert len(joined) == 3600

    doc = build_script("Hello, world! Next.")
    timings = estimate_word_timings(doc.sentences[0].words, 1200)
    assert len(timings) == 2
    assert timings[0].start_ms == 0
    assert timings[-1].end_ms == 1200
    assert timings[0].end_ms == timings[1].start_ms

    assert parse_range_header("bytes=0-99", 500) is not None
    assert parse_range_header("bytes=400-", 500).end == 499  # type: ignore[union-attr]
    assert parse_range_header("bytes=900-1000", 500) is None


def test_resolve_lang_defaults() -> None:
    assert resolve_lang("af_heart", "Hello world") == "en-us"
    assert resolve_lang("bf_emma", "Hello world") == "en-gb"
    assert resolve_lang("ef_dora", "La lluvia cae suavemente.") == "es"
    assert resolve_lang("ff_siwis", "La pluie dans la nuit.") == "fr-fr"
    assert resolve_lang("hf_alpha", "नमस्ते दुनिया") == "hi"
    assert resolve_lang("jf_alpha", "こんにちは") == "ja"
    assert resolve_lang("zf_xiaobei", "你好世界") == "cmn"
    # English audiobook read in an international timbre defaults to English
    assert resolve_lang("jf_alpha", "The midnight clock struck twelve.") == "en-us"
    assert resolve_lang("jf_alpha", "Hello", "ja") == "ja"
    # Unsupported/noisy catalog metadata falls back cleanly instead of crashing espeak
    assert resolve_lang("am_michael", "The midnight clock struck twelve.", "Danish") == "en-us"


async def test_segment_cache_coalescing_and_eviction() -> None:
    cache: SegmentCache[bytes] = SegmentCache(max_entries=2, max_bytes=10)
    calls = 0

    async def loader() -> tuple[bytes, int]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return b"123456", 6

    res1, res2 = await asyncio.gather(
        cache.get_or_create("k1", loader),
        cache.get_or_create("k1", loader),
    )
    assert calls == 1
    assert res1[0] == b"123456"
    assert res2[0] == b"123456"

    cache.set("k2", b"abcdef", 6)
    assert len(cache) == 1  # k1 evicted by max_bytes=10


async def test_tts_http_endpoints_caching_and_range() -> None:
    app, backend = _make_test_app()
    health = await _call(app, "GET", "/api/v1/tts/health")
    assert health.status_code == 200
    assert health.json()["voices"] == 54

    # Preview + caching + byte Range
    p1 = await _call(app, "GET", "/api/v1/tts/voices/af_heart/preview")
    assert p1.status_code == 200
    assert p1.headers["content-type"] == "audio/wav"
    assert p1.headers["x-cache-hit"] == "0"
    assert p1.content[:4] == b"RIFF"

    p2 = await _call(
        app,
        "GET",
        "/api/v1/tts/voices/af_heart/preview",
        headers={"Range": "bytes=0-43"},
    )
    assert p2.status_code == 206
    assert p2.headers["x-cache-hit"] == "1"
    assert len(p2.content) == 44
    assert len(backend.calls) == 1

    bad_range = await _call(
        app,
        "GET",
        "/api/v1/tts/voices/af_heart/preview",
        headers={"Range": "bytes=99999999-"},
    )
    assert bad_range.status_code == 416

    # Direct speak
    sp = await _call(
        app,
        "POST",
        "/api/v1/tts/speak",
        json={"text": "Midnight clock struck twelve.", "voice": "bm_george"},
    )
    assert sp.status_code == 200
    assert sp.headers["x-voice-id"] == "bm_george"
    timings = json.loads(sp.headers["x-word-timings"])
    assert [t["word"] for t in timings] == ["Midnight", "clock", "struck", "twelve."]


async def test_mid_sentence_switch_and_stream_endpoints() -> None:
    app, _ = _make_test_app()
    created = await _call(
        app,
        "POST",
        "/api/v1/tts/scripts",
        json={
            "title": "Demo",
            "text": "Halfway through this sentence the voice changes smoothly. Second sentence follows.",
        },
    )
    assert created.status_code == 200
    script = created.json()
    sid = script["script_id"]
    assert len(script["sentences"]) == 2

    # Switch mid-sentence at word_index=4 ("the voice changes smoothly.")
    sw = await _call(
        app,
        "POST",
        "/api/v1/tts/switch",
        json={
            "script_id": sid,
            "sentence_index": 0,
            "word_index": 4,
            "old_voice": "af_heart",
            "new_voice": "bm_george",
        },
    )
    assert sw.status_code == 200
    sw_body = sw.json()
    assert sw_body["remaining_text"] == "the voice changes smoothly."
    assert sw_body["new_voice"] == "bm_george"
    assert sw_body["timings"][0]["index"] == 4
    assert sw_body["audio_url"] is not None

    # Fetch the audio_url returned by /switch
    seg_audio = await _call(app, "GET", sw_body["audio_url"])
    assert seg_audio.status_code == 200
    assert seg_audio.headers["x-from-word"] == "4"
    assert seg_audio.content[:4] == b"RIFF"

    # Server-spliced combined mid-sentence switch clip
    spliced = await _call(
        app,
        "POST",
        "/api/v1/tts/switch/audio",
        json={
            "script_id": sid,
            "sentence_index": 0,
            "word_index": 4,
            "old_voice": "af_heart",
            "new_voice": "bm_george",
        },
    )
    assert spliced.status_code == 200
    assert int(spliced.headers["x-switched-at-ms"]) > 0
    assert spliced.content[:4] == b"RIFF"

    # NDJSON multi-sentence stream
    nd = await _call(
        app,
        "GET",
        f"/api/v1/tts/scripts/{sid}/stream",
        params={"voice": "af_heart", "format": "ndjson"},
    )
    assert nd.status_code == 200
    lines = [json.loads(line) for line in nd.text.strip().splitlines()]
    assert len(lines) == 2
    assert base64.b64decode(lines[0]["audio_base64"])[:4] == b"RIFF"


async def test_ingest_script_from_work_id(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _make_test_app()

    class _FakeResp:
        status_code = 200
        url = "https://example.invalid/book.txt"
        content = b"Chapter 1\n\nA strange glow lit the midnight library."

    class _FakeClient:
        async def get(self, url: str, timeout=None):  # type: ignore[no-untyped-def]
            return _FakeResp()

    monkeypatch.setattr("app.tts.router.get_client", lambda: _FakeClient())
    res = await _call(
        app,
        "POST",
        "/api/v1/tts/scripts",
        json={"work_id": "fakebook:42"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["title"] == "The Midnight Library"
    assert body["work_id"] == "fakebook:42"
    assert body["sentences"][0]["text"] == "A strange glow lit the midnight library."


def test_websocket_live_mid_sentence_switch() -> None:
    app, _ = _make_test_app()
    with TestClient(app) as client:  # type: ignore[arg-type]
        script = client.post(
            "/api/v1/tts/scripts",
            json={"text": "First sentence has six words here. Second sentence too."},
        ).json()
        with client.websocket_connect("/api/v1/tts/live") as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}

            ws.send_json(
                {
                    "type": "switch_voice",
                    "script_id": script["script_id"],
                    "sentence_index": 0,
                    "word_index": 3,
                    "voice": "am_michael",
                    "format": "wav",
                }
            )
            meta0 = ws.receive_json()
            assert meta0["type"] == "chunk_meta"
            assert meta0["sentence_index"] == 0
            assert meta0["from_word"] == 3
            assert meta0["voice"] == "am_michael"
            assert meta0["switched"] is True
            audio0 = ws.receive_bytes()
            assert audio0[:4] == b"RIFF"

            meta1 = ws.receive_json()
            assert meta1["sentence_index"] == 1
            assert meta1["from_word"] == 0
            audio1 = ws.receive_bytes()
            assert audio1[:4] == b"RIFF"

            assert ws.receive_json() == {"type": "done"}


def _build_test_pdf(
    pages: list[list[str]],
    *,
    title: str = "Sample PDF Book",
    outlines: list[tuple[str, int]] | None = None,
) -> bytes:
    """Create a minimal valid multi-page PDF with text lines and optional outline bookmarks."""
    objects: list[bytes] = []

    def _add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    def _esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    font_id = _add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_placeholder_id = _add(b"")  # id = 2
    page_ids: list[int] = []

    for lines in pages:
        stream_cmds = ["BT", "/F1 12 Tf", "72 720 Td", "16 TL"]
        for idx, line in enumerate(lines):
            if idx > 0:
                stream_cmds.append("T*")
            stream_cmds.append(f"({_esc(line)}) Tj")
        stream_cmds.append("ET")
        stream_bytes = "\n".join(stream_cmds).encode("latin-1")
        content_id = _add(
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream"
        )
        page_id = _add(
            f"<< /Type /Page /Parent {pages_placeholder_id} 0 R "
            f"/MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_placeholder_id - 1] = (
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    )

    outline_root_part = ""
    if outlines:
        outline_root_id = len(objects) + 1
        item_ids = list(range(outline_root_id + 1, outline_root_id + 1 + len(outlines)))
        _add(
            f"<< /Type /Outlines /First {item_ids[0]} 0 R "
            f"/Last {item_ids[-1]} 0 R /Count {len(outlines)} >>".encode("ascii")
        )
        for i, (bm_title, page_idx) in enumerate(outlines):
            pid = page_ids[page_idx]
            prev_s = f"/Prev {item_ids[i - 1]} 0 R " if i > 0 else ""
            next_s = f"/Next {item_ids[i + 1]} 0 R " if i + 1 < len(item_ids) else ""
            _add(
                f"<< /Title ({_esc(bm_title)}) /Parent {outline_root_id} 0 R "
                f"{prev_s}{next_s}/Dest [{pid} 0 R /XYZ 0 792 0] >>".encode("ascii")
            )
        outline_root_part = f" /Outlines {outline_root_id} 0 R"

    info_id = _add(f"<< /Title ({_esc(title)}) >>".encode("ascii"))
    catalog_id = _add(
        f"<< /Type /Catalog /Pages {pages_placeholder_id} 0 R{outline_root_part} >>".encode("ascii")
    )

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{obj_num} 0 obj\n".encode("ascii"))
        buf.write(body)
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


def test_acoustic_alignment_and_full_sentence_prosody() -> None:
    # Two spoken bursts separated by a quiet valley around 500 ms
    sr = 24000
    t1 = np.arange(int(sr * 0.45), dtype=np.float32) / sr
    t2 = np.arange(int(sr * 0.45), dtype=np.float32) / sr
    silence = np.zeros(int(sr * 0.12), dtype=np.float32)
    pcm = np.concatenate([0.3 * np.sin(2 * np.pi * 300 * t1), silence, 0.3 * np.sin(2 * np.pi * 300 * t2)])

    doc = build_script("Hello world.\n\nNew paragraph here.\n\nChapter 2\n\nFinal line.")
    assert doc.sentences[0].is_paragraph_end is True
    assert doc.sentences[0].pause_after_ms == 420
    assert doc.sentences[1].pause_after_ms == 750

    two_words = build_script("Alpha beta.").sentences[0].words
    aligned = align_word_timings(two_words, pcm, sr, search_window_ms=180)
    assert len(aligned) == 2
    assert 430 <= aligned[0].end_ms <= 590
    assert aligned[1].start_ms == aligned[0].end_ms

    sliced = slice_pcm_at_ms(pcm, start_ms=aligned[1].start_ms, sample_rate=sr)
    assert len(sliced) > 0 and len(sliced) < len(pcm)


async def test_mid_sentence_switch_preserves_full_sentence_context() -> None:
    app, backend = _make_test_app()
    sentence = "The rain tapped softly against the library window."
    created = await _call(
        app,
        "POST",
        "/api/v1/tts/scripts",
        json={"text": sentence},
    )
    sid = created.json()["script_id"]

    sw = await _call(
        app,
        "POST",
        "/api/v1/tts/switch",
        json={
            "script_id": sid,
            "sentence_index": 0,
            "word_index": 4,
            "old_voice": "af_heart",
            "new_voice": "bm_george",
        },
    )
    assert sw.status_code == 200
    # Backend must have been invoked with the FULL sentence text so Kokoro preserves prosody
    assert backend.calls[-1][0] == sentence
    assert backend.calls[-1][1] == "bm_george"
    body = sw.json()
    assert body["timings"][0]["index"] == 4
    assert body["timings"][0]["start_ms"] == 0


async def test_pdf_extraction_upload_and_work_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_bytes = _build_test_pdf(
        [
            ["Running Header", "This is a won-", "derful opening page.", "1"],
            ["Running Header", "Second page keeps", "the story moving.", "2"],
            ["Running Header", "Final chapter brings", "calm closure.", "3"],
        ],
        title="Midnight PDF",
        outlines=[("Opening", 0), ("Closure", 2)],
    )
    extracted = extract_text_from_bytes(pdf_bytes, "pdf")
    assert "wonderful opening page." in extracted
    assert "Running Header" not in extracted
    assert "## Opening" in extracted
    assert "## Closure" in extracted

    # Page range extraction
    page2_only = extract_text_from_bytes(pdf_bytes, "pdf", page_start=2, page_end=2)
    assert "Second page keeps the story moving." in page2_only
    assert "opening page" not in page2_only

    # Empty image-only PDF fails clearly
    empty_pdf = _build_test_pdf([[]])
    with pytest.raises(ValueError, match="no extractable text"):
        extract_text_from_bytes(empty_pdf, "pdf")

    # Upload endpoint + work_id extract endpoint
    backend = FakeKokoroBackend()
    tts = TTSService(backend=backend)
    pdf_work = Work(
        id="fakebook:99",
        source="fakebook",
        kind=Kind.book,
        title="Midnight PDF",
        language="en",
        assets=[Asset(format="pdf", url="https://example.invalid/book.pdf")],
    )
    app = create_app(connectors=[FakeBookConnector([pdf_work])], tts_service=tts)

    up = await _call(
        app,
        "POST",
        "/api/v1/tts/scripts/upload?filename=midnight.pdf",
        content=pdf_bytes,
    )
    assert up.status_code == 200
    up_body = up.json()
    assert up_body["title"] == "Midnight PDF"
    assert len(up_body["chapters"]) >= 2

    class _FakePdfResp:
        status_code = 200
        url = "https://example.invalid/book.pdf"
        content = pdf_bytes

    class _FakeClient:
        async def get(self, url: str, timeout=None):  # type: ignore[no-untyped-def]
            return _FakePdfResp()

    monkeypatch.setattr("app.tts.router.get_client", lambda: _FakeClient())
    ex = await _call(
        app,
        "POST",
        "/api/v1/tts/extract",
        json={"work_id": "fakebook:99", "page_start": 1, "page_end": 2},
    )
    assert ex.status_code == 200
    ex_body = ex.json()
    assert ex_body["format"] == "pdf"
    assert ex_body["total_pages"] == 3
    assert ex_body["pages_extracted"] == 2
    assert "wonderful opening page." in ex_body["text"]
