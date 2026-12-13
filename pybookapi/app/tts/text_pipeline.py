from __future__ import annotations

import hashlib
import io
import re
import threading
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, OrderedDict
from dataclasses import dataclass

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

_WHITESPACE_RE = re.compile(r"\s+")
_CHAPTER_HEADING_RE = re.compile(
    r"^(?:#{1,3}\s+.+|(?:Chapter|Part|Book|Prologue|Epilogue)\s+"
    r"(?:\d+|[IVXLCDM]+|One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten)\b[^\n,.!?]{0,70}"
    r"|(?:Prologue|Epilogue)(?:[:\-—]\s+[^\n,.!?]{0,70})?)$"
)
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bMr\.)(?<!\bMrs\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bProf\.)(?<!\bSt\.)(?<!\bvs\.)(?<!\betc\.)"
    r"(?<=[.!?…])\s+(?=[\"“'(\[]?[A-Z0-9\u00C0-\u024F\u0900-\u097F\u3040-\u30FF\u4E00-\u9FFF])"
)
_WORD_RE = re.compile(r"\S+")


class WordSpan(BaseModel):
    index: int
    text: str
    char_start: int
    char_end: int


class SentenceSegment(BaseModel):
    index: int
    chapter_index: int
    paragraph_index: int = 0
    is_paragraph_end: bool = False
    pause_after_ms: int = 160
    text: str
    content_hash: str
    words: list[WordSpan] = Field(default_factory=list)


class ChapterSegment(BaseModel):
    index: int
    title: str
    sentence_start: int
    sentence_end: int


class ScriptDocument(BaseModel):
    script_id: str
    title: str
    language: str = "auto"
    work_id: str | None = None
    chapters: list[ChapterSegment] = Field(default_factory=list)
    sentences: list[SentenceSegment] = Field(default_factory=list)
    total_characters: int = 0


def normalize_text(text: str) -> str:
    """Collapse excessive whitespace while preserving sentence punctuation."""
    return _WHITESPACE_RE.sub(" ", text).strip()


def content_hash(text: str) -> str:
    """Stable short content hash for a normalized text chunk."""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()[:16]


def tokenize_words(sentence: str) -> list[WordSpan]:
    """Split a sentence into word tokens with character offsets."""
    return [
        WordSpan(
            index=idx,
            text=match.group(0),
            char_start=match.start(),
            char_end=match.end(),
        )
        for idx, match in enumerate(_WORD_RE.finditer(sentence))
    ]


def _split_long_sentence(sentence: str, max_chars: int) -> list[str]:
    """Split a sentence exceeding max_chars at clause boundaries or word spaces."""
    text = sentence.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    out: list[str] = []
    while len(text) > max_chars:
        window = text[:max_chars]
        cut = -1
        for sep in ("; ", ": ", " — ", ", ", " - ", " "):
            pos = window.rfind(sep)
            if pos >= max_chars // 3:
                cut = pos + len(sep.rstrip())
                break
        if cut <= 0:
            cut = max_chars
        part = text[:cut].strip()
        if part:
            out.append(part)
        text = text[cut:].strip()
    if text:
        out.append(text)
    return out


def _split_sentences(paragraph: str, max_chars: int) -> list[str]:
    """Split a paragraph into clean sentences bounded by max_chars."""
    clean = normalize_text(paragraph)
    if not clean:
        return []
    # Also split on CJK/Devanagari full stops when followed by text
    parts = re.split(r"(?<=[。！？।॥])\s*", clean)
    sentences: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        for sent in _SENTENCE_SPLIT_RE.split(part):
            sentences.extend(_split_long_sentence(sent, max_chars))
    return sentences


def _extract_chapters(text: str) -> list[tuple[str, list[str]]]:
    """Group raw text into (chapter_title, paragraphs) tuples."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n+", text.replace("\r\n", "\n")) if b.strip()]
    chapters: list[tuple[str, list[str]]] = []
    current_title = "Chapter 1"
    current_paras: list[str] = []

    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        first_line = lines[0]
        if len(first_line) <= 90 and _CHAPTER_HEADING_RE.match(first_line):
            if current_paras:
                chapters.append((current_title, current_paras))
                current_paras = []
            current_title = first_line.lstrip("#").strip()
            rest = " ".join(lines[1:]).strip()
            if rest:
                current_paras.append(rest)
        else:
            current_paras.append(" ".join(lines))

    if current_paras or not chapters:
        chapters.append((current_title, current_paras))
    return chapters


def build_script(
    text: str,
    *,
    title: str = "Untitled",
    language: str = "auto",
    work_id: str | None = None,
    max_chars: int = 450,
) -> ScriptDocument:
    """Convert raw text into a canonical chapter/sentence/word ScriptDocument."""
    raw_chapters = _extract_chapters(text)
    chapters: list[ChapterSegment] = []
    sentences: list[SentenceSegment] = []
    total_chars = 0
    para_counter = 0

    for chap_idx, (chap_title, paras) in enumerate(raw_chapters):
        start_idx = len(sentences)
        for para in paras:
            para_sents = _split_sentences(para, max_chars=max_chars)
            if not para_sents:
                continue
            for p_pos, sent_text in enumerate(para_sents):
                sent_idx = len(sentences)
                is_para_end = p_pos == len(para_sents) - 1
                sentences.append(
                    SentenceSegment(
                        index=sent_idx,
                        chapter_index=chap_idx,
                        paragraph_index=para_counter,
                        is_paragraph_end=is_para_end,
                        pause_after_ms=420 if is_para_end else 160,
                        text=sent_text,
                        content_hash=content_hash(sent_text),
                        words=tokenize_words(sent_text),
                    )
                )
                total_chars += len(sent_text)
            para_counter += 1
        end_idx = len(sentences)
        if end_idx > start_idx:
            # Give a deeper breath at chapter boundaries
            sentences[end_idx - 1].pause_after_ms = 750
            chapters.append(
                ChapterSegment(
                    index=chap_idx,
                    title=chap_title,
                    sentence_start=start_idx,
                    sentence_end=end_idx,
                )
            )

    if not sentences:
        raise ValueError("text contains no speakable sentences")

    # Re-index chapters sequentially if empty heading blocks were skipped
    for idx, chap in enumerate(chapters):
        chap.index = idx

    digest_input = f"{title}\n{language}\n" + "\n".join(s.content_hash for s in sentences)
    script_id = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:16]
    return ScriptDocument(
        script_id=script_id,
        title=title.strip() or "Untitled",
        language=language,
        work_id=work_id,
        chapters=chapters,
        sentences=sentences,
        total_characters=total_chars,
    )


def _strip_gutenberg_boilerplate(text: str) -> str:
    start_m = re.search(
        r"\*\*\*\s*START OF (?:THE|THIS) PROJECT GUTENBERG[^\n]*\*\*\*",
        text,
        re.IGNORECASE,
    )
    if start_m:
        text = text[start_m.end() :]
    end_m = re.search(
        r"\*\*\*\s*END OF (?:THE|THIS) PROJECT GUTENBERG[^\n]*\*\*\*",
        text,
        re.IGNORECASE,
    )
    if end_m:
        text = text[: end_m.start()]
    return text.strip()


def _html_to_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript"]):
        tag.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n").splitlines()]
    return "\n\n".join(ln for ln in lines if ln)


def _epub_to_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        opf_path: str | None = None
        if "META-INF/container.xml" in names:
            root = ET.fromstring(zf.read("META-INF/container.xml"))
            for elem in root.iter():
                if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break

        spine_files: list[str] = []
        if opf_path and opf_path in names:
            opf_dir = "/".join(opf_path.split("/")[:-1])
            opf_root = ET.fromstring(zf.read(opf_path))
            manifest: dict[str, tuple[str, str]] = {}
            for item in opf_root.iter():
                if item.tag.endswith("item"):
                    iid = item.attrib.get("id", "")
                    href = item.attrib.get("href", "")
                    mtype = item.attrib.get("media-type", "")
                    if iid and href:
                        full = f"{opf_dir}/{href}".lstrip("/")
                        manifest[iid] = (full, mtype)
            for ref in opf_root.iter():
                if ref.tag.endswith("itemref"):
                    idref = ref.attrib.get("idref", "")
                    if idref in manifest:
                        full, mtype = manifest[idref]
                        if "html" in mtype or full.lower().endswith((".xhtml", ".html", ".htm")):
                            spine_files.append(full)

        if not spine_files:
            spine_files = sorted(
                n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))
            )

        chunks: list[str] = []
        for path in spine_files:
            if path in names:
                extracted = _html_to_text(zf.read(path).decode("utf-8", errors="replace"))
                if extracted:
                    chunks.append(extracted)
        return "\n\n".join(chunks)


_PAGE_NUM_RE = re.compile(
    r"^(?:page\s*)?\d{1,4}(?:\s*(?:/|of)\s*\d{1,4})?$|^[ivxlcdm]{1,6}$",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ExtractedPdf:
    text: str
    total_pages: int
    pages_extracted: int
    title: str | None
    chapters: list[str]


def _collect_pdf_outline(reader: object) -> dict[int, str]:
    """Map 0-based page index -> first outline bookmark title if present."""
    from pypdf.errors import PyPdfError

    page_titles: dict[int, str] = {}
    try:
        outline = getattr(reader, "outline", None)
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError):
        return page_titles
    if not outline:
        return page_titles

    def _walk(items: object) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if isinstance(item, list):
                _walk(item)
                continue
            title = str(getattr(item, "title", "") or "").strip()
            if not title:
                continue
            page_idx: int | None = None
            try:
                page_idx = reader.get_destination_page_number(item)  # type: ignore[attr-defined]
            except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, IndexError):
                page_idx = None
            if isinstance(page_idx, int) and page_idx >= 0 and page_idx not in page_titles:
                page_titles[page_idx] = title

    _walk(outline)
    return page_titles


_DROP_CAP_CHAPTER_RE = re.compile(
    r"^([A-Z])\s+(\d{1,3})\s+([A-Z0-9][A-Z0-9\s,?'’\-:]{2,80}?)\s+([a-z]{1,14}\b.*)$"
)
_INLINE_PREPOSITION_END_RE = re.compile(r"\b(?:in|see|of|to|from|by|as|or|and|\()\s*$", re.IGNORECASE)


def _reflow_pdf_page_lines(lines: list[str]) -> str:
    """Rejoin wrapped PDF column lines into natural paragraphs."""
    paragraphs: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            paragraphs.append(" ".join(buf).strip())
            buf.clear()

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        is_inline_continuation = bool(buf and _INLINE_PREPOSITION_END_RE.search(buf[-1]))
        if (
            not is_inline_continuation
            and len(line) <= 90
            and _CHAPTER_HEADING_RE.match(line)
        ):
            _flush()
            paragraphs.append(line)
            continue
        if buf and line[0] in ",.;:)!?":
            buf[-1] = buf[-1] + line
            continue
        if buf and buf[-1].endswith("-") and not buf[-1].endswith("--") and line[0].islower():
            buf[-1] = buf[-1][:-1] + line
            continue
        if (
            buf
            and re.search(r"[.!?…\"”')]$", buf[-1])
            and len(buf[-1]) < 62
            and line[0].isupper()
        ):
            _flush()
        buf.append(line)
    _flush()

    normalized: list[str] = []
    for para in paragraphs:
        m = _DROP_CAP_CHAPTER_RE.match(para)
        if m:
            drop_letter, chap_num, heading, rest = m.groups()
            normalized.append(f"## Chapter {chap_num}: {heading.strip()}")
            normalized.append(f"{drop_letter}{rest}")
        else:
            normalized.append(para)
    return "\n\n".join(p for p in normalized if p)


def extract_pdf_details(
    data: bytes,
    *,
    page_start: int | None = None,
    page_end: int | None = None,
    max_chars: int = 400_000,
) -> ExtractedPdf:
    """Extract clean, paragraph-reflowed text and outline chapters from PDF bytes."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
    except (PyPdfError, ValueError, OSError, TypeError) as exc:
        raise ValueError(f"failed to parse PDF: {exc}") from exc

    if reader.is_encrypted:
        try:
            res = reader.decrypt("")
        except (PyPdfError, ValueError, TypeError) as exc:
            raise ValueError("PDF is password-protected and cannot be read") from exc
        if res == 0:
            raise ValueError("PDF is password-protected and cannot be read")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("PDF has no pages")

    start_idx = max(0, (page_start - 1) if page_start is not None else 0)
    end_idx = min(total_pages, page_end if page_end is not None else total_pages)
    if start_idx >= end_idx:
        raise ValueError(f"page range {page_start}..{page_end} is out of bounds for {total_pages} pages")

    outline_titles = _collect_pdf_outline(reader)
    raw_pages: list[tuple[int, list[str]]] = []
    for p_idx in range(start_idx, end_idx):
        try:
            page_text = reader.pages[p_idx].extract_text() or ""
        except (PyPdfError, ValueError, KeyError, TypeError, IndexError):
            page_text = ""
        page_text = page_text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00ad", "")
        page_text = re.sub(r"([A-Za-z])-\n([a-z])", r"\1\2", page_text)
        lines = [ln.strip() for ln in page_text.splitlines()]
        raw_pages.append((p_idx, lines))

    # Detect repeated running headers/footers across pages
    edge_counts: Counter[str] = Counter()
    non_empty_pages = [lines for _, lines in raw_pages if any(ln for ln in lines)]
    if len(non_empty_pages) >= 3:
        for lines in non_empty_pages:
            trimmed = [ln for ln in lines if ln]
            if trimmed:
                edge_counts[re.sub(r"\d+", "#", trimmed[0].lower())] += 1
                if len(trimmed) > 1:
                    edge_counts[re.sub(r"\d+", "#", trimmed[-1].lower())] += 1
    repeat_threshold = max(2, len(non_empty_pages) // 3)
    repeated_edges = {k for k, cnt in edge_counts.items() if cnt >= repeat_threshold and len(k) <= 90}

    cleaned_chunks: list[str] = []
    found_chapters: list[str] = []
    for p_idx, lines in raw_pages:
        non_empty = [ln for ln in lines if ln]
        if not non_empty:
            continue
        # Strip top/bottom running headers, footers, and standalone page numbers
        filtered: list[str] = []
        first_seen = False
        last_non_empty_idx = max((i for i, ln in enumerate(lines) if ln), default=-1)
        for i, ln in enumerate(lines):
            if not ln:
                filtered.append("")
                continue
            is_first = not first_seen
            first_seen = True
            is_last = i == last_non_empty_idx
            norm = re.sub(r"\d+", "#", ln.lower())
            if (is_first or is_last) and (_PAGE_NUM_RE.match(ln) or norm in repeated_edges):
                continue
            filtered.append(ln)

        reflowed = _reflow_pdf_page_lines(filtered)
        if not reflowed:
            continue
        bookmark = outline_titles.get(p_idx)
        if bookmark and not reflowed.lstrip().lower().startswith(bookmark.lower()):
            cleaned_chunks.append(f"## {bookmark}\n\n{reflowed}")
            found_chapters.append(bookmark)
        else:
            cleaned_chunks.append(reflowed)

    full_text = "\n\n".join(cleaned_chunks).strip()
    if not full_text:
        raise ValueError(
            "PDF contains no extractable text (it may be a scanned image-only PDF)"
        )
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars]

    meta_title: str | None = None
    try:
        raw_meta_title = getattr(reader.metadata, "title", None) if reader.metadata else None
        if raw_meta_title and str(raw_meta_title).strip():
            meta_title = str(raw_meta_title).strip()
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError):
        meta_title = None

    return ExtractedPdf(
        text=full_text,
        total_pages=total_pages,
        pages_extracted=end_idx - start_idx,
        title=meta_title,
        chapters=found_chapters,
    )


def _pdf_to_text(
    data: bytes,
    *,
    page_start: int | None = None,
    page_end: int | None = None,
    max_chars: int = 400_000,
) -> str:
    return extract_pdf_details(
        data, page_start=page_start, page_end=page_end, max_chars=max_chars
    ).text


def extract_text_from_bytes(
    data: bytes,
    fmt: str,
    *,
    max_chars: int = 400_000,
    page_start: int | None = None,
    page_end: int | None = None,
) -> str:
    """Extract readable text from txt, html/xhtml, epub, or pdf bytes."""
    fmt_low = fmt.lower().lstrip(".")
    if fmt_low == "epub":
        text = _epub_to_text(data)
    elif fmt_low == "pdf":
        text = _pdf_to_text(
            data, page_start=page_start, page_end=page_end, max_chars=max_chars
        )
    elif fmt_low in {"html", "htm", "xhtml"}:
        text = _html_to_text(data.decode("utf-8", errors="replace"))
    elif fmt_low in {"txt", "md", "text"}:
        text = _strip_gutenberg_boilerplate(data.decode("utf-8", errors="replace"))
    else:
        raise ValueError(f"unsupported book asset format for TTS: {fmt!r}")
    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


class ScriptStore:
    """Thread-safe bounded LRU store of canonical ScriptDocuments."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max = max(1, max_entries)
        self._data: OrderedDict[str, ScriptDocument] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, doc: ScriptDocument) -> ScriptDocument:
        with self._lock:
            self._data[doc.script_id] = doc
            self._data.move_to_end(doc.script_id)
            while len(self._data) > self._max:
                self._data.popitem(last=False)
        return doc

    def get(self, script_id: str) -> ScriptDocument | None:
        with self._lock:
            doc = self._data.get(script_id)
            if doc is not None:
                self._data.move_to_end(script_id)
            return doc

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
