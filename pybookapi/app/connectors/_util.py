from __future__ import annotations

import re
from collections.abc import Iterable
from xml.etree import ElementTree as ET

_SLUG = re.compile(r"[^a-z0-9]+")
_YEAR = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")
_DOI = re.compile(r"\b(10\.\d{4,9}/[-._;()/:a-z0-9]+)\b", re.IGNORECASE)
_ARXIV = re.compile(
    r"^(?:(?:https?://)?arxiv\.org/(?:abs|pdf)/|arxiv:\s*)?"
    r"(\d{4}\.\d{4,5}(?:v\d+)?|[a-z][a-z-]+(?:\.[a-z]{2})?/\d{7}(?:v\d+)?)$",
    re.IGNORECASE,
)
_ISBN_PREFIX = re.compile(r"^isbn(?:-1[03])?\s*[:#]?\s*", re.IGNORECASE)


def localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def find_children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if localname(child.tag) == name]


def first_child(element: ET.Element, name: str) -> ET.Element | None:
    for child in element:
        if localname(child.tag) == name:
            return child
    return None


def child_text(element: ET.Element, name: str) -> str | None:
    child = first_child(element, name)
    if child is None:
        return None
    text = "".join(child.itertext()).strip()
    return text or None


def attr_links(element: ET.Element) -> list[tuple[str, str, str]]:
    """Return (rel, type, href) for every <link> child of an Atom entry."""
    out: list[tuple[str, str, str]] = []
    for child in element:
        if localname(child.tag) != "link":
            continue
        href = child.get("href")
        if href:
            out.append((child.get("rel", ""), child.get("type", ""), href))
    return out


def slugify(value: str) -> str:
    return _SLUG.sub("-", value.lower()).strip("-") or "unknown"


def year_of(*values: str | None) -> int | None:
    for value in values:
        if not value:
            continue
        match = _YEAR.search(value)
        if match:
            return int(match.group(1))
    return None


def clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = " ".join(value.split())
    return value or None


def first(values: Iterable[str | None]) -> str | None:
    for value in values:
        if value:
            return value
    return None


def words(value: str | None) -> list[str]:
    return re.findall(r"[a-z0-9]+", (value or "").casefold())


def matches_all(text: str | None, query: str) -> bool:
    needle = set(words(query))
    if not needle:
        return True
    return needle.issubset(set(words(text)))


def extract_doi(value: str | None) -> str | None:
    match = _DOI.search(value or "")
    if not match:
        return None
    doi = match.group(1).rstrip(".,;:)]}").strip()
    return doi or None


def extract_arxiv(value: str | None) -> str | None:
    text = (value or "").strip().rstrip("/")
    if not text or extract_doi(text):
        return None
    match = _ARXIV.match(text)
    return match.group(1) if match else None


def _isbn10_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(digits):
        value = 10 if char == "X" else int(char)
        total += value * (10 - index)
    return total % 11 == 0


def _isbn13_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(digits):
        total += int(char) * (1 if index % 2 == 0 else 3)
    return total % 10 == 0


def normalize_isbn(value: str | None) -> str | None:
    text = _ISBN_PREFIX.sub("", (value or "").strip())
    if not re.fullmatch(r"[0-9Xx\-\s]+", text):
        return None
    digits = re.sub(r"[^0-9Xx]", "", text).upper()
    if len(digits) == 10 and _isbn10_ok(digits):
        return digits
    if len(digits) == 13 and _isbn13_ok(digits):
        return digits
    return None


def title_rank(title: str | None, query: str) -> int:
    haystack = " ".join(words(title))
    needle = " ".join(words(query))
    if not needle:
        return 3
    if haystack == needle:
        return 0
    if haystack.startswith(needle):
        return 1
    if needle in haystack:
        return 2
    return 3
