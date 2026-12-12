from __future__ import annotations

import hashlib
import io
import re
import threading
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

_WHITESPACE_RE = re.compile(r"\s+")
_CHAPTER_HEADING_RE = re.compile(
    r"^(?:#{1,3}\s+.+|(?:chapter|part|book|prologue|epilogue)\b[^\n]{0,80})$",
    re.IGNORECASE,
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
    max_chars: int = 320,
) -> ScriptDocument:
    """Convert raw text into a canonical chapter/sentence/word ScriptDocument."""
    raw_chapters = _extract_chapters(text)
    chapters: list[ChapterSegment] = []
    sentences: list[SentenceSegment] = []
    total_chars = 0

    for chap_idx, (chap_title, paras) in enumerate(raw_chapters):
        start_idx = len(sentences)
        for para in paras:
            for sent_text in _split_sentences(para, max_chars=max_chars):
                sent_idx = len(sentences)
                sentences.append(
                    SentenceSegment(
                        index=sent_idx,
                        chapter_index=chap_idx,
                        text=sent_text,
                        content_hash=content_hash(sent_text),
                        words=tokenize_words(sent_text),
                    )
                )
                total_chars += len(sent_text)
        end_idx = len(sentences)
        if end_idx > start_idx:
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


def extract_text_from_bytes(data: bytes, fmt: str, *, max_chars: int = 400_000) -> str:
    """Extract readable text from txt, html/xhtml, or epub bytes."""
    fmt_low = fmt.lower().lstrip(".")
    if fmt_low == "epub":
        text = _epub_to_text(data)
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
