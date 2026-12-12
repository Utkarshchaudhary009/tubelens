from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

from ..models import Asset, Kind, Work
from ._util import normalize_isbn, title_rank, year_of
from .base import Connector, ConnectorError

_SEARCH = "https://archive.org/advancedsearch.php"
_META = "https://archive.org/metadata"
_IMG = "https://archive.org/services/img"
_FILE_FORMATS = {
    "EPUB": "epub",
    "Text PDF": "pdf",
    "Additional Text PDF": "pdf",
    "PDF": "pdf",
    "CBZ": "cbz",
    "64Kbps MP3": "mp3",
    "VBR MP3": "mp3",
    "MP3": "mp3",
}


def _kind(mediatype: str | None) -> Kind:
    if mediatype == "audio":
        return Kind.audiobook
    if mediatype in {"movies", "image"}:
        return Kind.comics
    return Kind.book


def _has_downloadable_format(doc: dict[str, Any]) -> bool:
    restricted = str(doc.get("access-restricted-item", "")).lower() == "true"
    if restricted:
        return False
    raw_formats = doc.get("format") or []
    if isinstance(raw_formats, str):
        raw_formats = [raw_formats]
    return any(fmt in _FILE_FORMATS for fmt in raw_formats)


def _extract_assets(external_id: str, files: list[dict[str, Any]]) -> list[Asset]:
    assets: list[Asset] = []
    seen: set[tuple[str, str]] = set()
    for file in files:
        if str(file.get("private", "")).lower() == "true":
            continue
        name = file.get("name")
        fmt = _FILE_FORMATS.get(file.get("format", ""))
        if not name or not fmt or (fmt, name) in seen:
            continue
        seen.add((fmt, name))
        try:
            size = int(file["size"]) if file.get("size") else None
        except (TypeError, ValueError):
            size = None
        assets.append(
            Asset(
                format=fmt,
                url=f"https://archive.org/download/{external_id}/{quote(name)}",
                size=size,
            )
        )
        if len(assets) >= 25:
            break
    return assets


class InternetArchiveConnector(Connector):
    id = "internetarchive"
    kinds = (Kind.book, Kind.audiobook, Kind.comics, Kind.magazine)
    description = "Internet Archive texts, magazines and audio collections"

    @staticmethod
    def _work(doc: dict[str, Any]) -> Work | None:
        identifier = doc.get("identifier")
        if not identifier:
            return None
        creators = doc.get("creator")
        if isinstance(creators, str):
            authors = [creators]
        elif isinstance(creators, list):
            authors = [str(name) for name in creators]
        else:
            authors = []
        subjects = doc.get("subject")
        if isinstance(subjects, str):
            subjects = [subjects]
        elif not isinstance(subjects, list):
            subjects = []
        publishers = doc.get("publisher")
        if isinstance(publishers, str):
            publishers = [publishers]
        elif not isinstance(publishers, list):
            publishers = []
        isbns = doc.get("isbn")
        if isinstance(isbns, str):
            isbns = [isbns]
        elif not isinstance(isbns, list):
            isbns = []
        pages = doc.get("imagecount")
        try:
            pages = int(pages) if pages is not None else None
        except (TypeError, ValueError):
            pages = None
        language = doc.get("language")
        if isinstance(language, list):
            language = language[0] if language else None
        elif language is not None:
            language = str(language)
        title = doc.get("title")
        if isinstance(title, list):
            title = title[0] if title else None
        return Work(
            id=f"internetarchive:{identifier}",
            source="internetarchive",
            kind=_kind(doc.get("mediatype")),
            title=str(title) if title else identifier,
            authors=authors,
            year=year_of(str(doc.get("year") or doc.get("date") or "")),
            language=language,
            publisher=(str(publishers[0]) if publishers else None),
            pages=pages,
            isbn=[str(value) for value in isbns][:10],
            cover=f"{_IMG}/{identifier}",
            subjects=[str(subject) for subject in subjects][:20],
            identifiers={"internetarchive": str(identifier)},
            source_url=f"https://archive.org/details/{identifier}",
            license="archive-terms",
            raw=doc,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        isbn = normalize_isbn(query)
        phrase = " ".join(query.replace('"', " ").split())
        expression = (
            f"isbn:({isbn})"
            if isbn
            else f'(title:("{phrase}") OR creator:("{phrase}"))'
        )
        rows = max(limit * 4, 20, offset + limit)
        page = 1
        data = await self._get_json(
            _SEARCH,
            params=[
                ("q", expression),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "creator"),
                ("fl[]", "year"),
                ("fl[]", "date"),
                ("fl[]", "mediatype"),
                ("fl[]", "language"),
                ("fl[]", "subject"),
                ("fl[]", "publisher"),
                ("fl[]", "isbn"),
                ("fl[]", "imagecount"),
                ("fl[]", "format"),
                ("fl[]", "access-restricted-item"),
                ("rows", str(rows)),
                ("page", str(page)),
                ("output", "json"),
                ("sort[]", "downloads desc"),
            ],
        )
        docs = (((data or {}).get("response") or {}).get("docs")) or []
        pairs: list[tuple[dict[str, Any], Work]] = []
        for doc in docs:
            work = self._work(doc)
            if work is not None:
                pairs.append((doc, work))
        pairs.sort(
            key=lambda pair: (
                1 if str(pair[0].get("access-restricted-item", "")).lower() == "true" else 0,
                title_rank(pair[1].title, query),
                0 if _has_downloadable_format(pair[0]) else 1,
                len(pair[1].title),
            )
        )
        page_pairs = pairs[offset : offset + limit]
        await self._enrich_assets(page_pairs)
        return [work for _, work in page_pairs]

    async def _enrich_assets(self, pairs: list[tuple[dict[str, Any], Work]]) -> None:
        enrich = [
            (doc, work)
            for doc, work in pairs
            if _has_downloadable_format(doc)
        ][:5]
        if not enrich:
            return

        async def fill(work: Work) -> None:
            ident = work.identifiers.get("internetarchive") or ""
            if not ident:
                return
            try:
                meta = await self._get_json(f"{_META}/{ident}")
            except ConnectorError:
                return
            work.assets = _extract_assets(ident, (meta or {}).get("files") or [])

        await asyncio.gather(*(fill(work) for _, work in enrich))

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category:
            phrase = " ".join(category.replace('"', " ").split())
            expression = (
                f'subject:("{phrase}") AND mediatype:(texts) '
                "AND NOT access-restricted-item:true"
            )
        else:
            expression = "mediatype:(texts) AND NOT access-restricted-item:true"
        rows = max(limit * 2, 20, offset + limit)
        data = await self._get_json(
            _SEARCH,
            params=[
                ("q", expression),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "creator"),
                ("fl[]", "year"),
                ("fl[]", "date"),
                ("fl[]", "mediatype"),
                ("fl[]", "language"),
                ("fl[]", "subject"),
                ("fl[]", "publisher"),
                ("fl[]", "isbn"),
                ("fl[]", "imagecount"),
                ("fl[]", "format"),
                ("fl[]", "access-restricted-item"),
                ("rows", str(rows)),
                ("page", "1"),
                ("output", "json"),
                ("sort[]", "downloads desc"),
            ],
        )
        docs = (((data or {}).get("response") or {}).get("docs")) or []
        pairs: list[tuple[dict[str, Any], Work]] = []
        for doc in docs:
            work = self._work(doc)
            if work is not None:
                pairs.append((doc, work))
        pairs.sort(key=lambda pair: 0 if _has_downloadable_format(pair[0]) else 1)
        page_pairs = pairs[offset : offset + limit]
        await self._enrich_assets(page_pairs)
        return [work for _, work in page_pairs]

    async def detail(self, external_id: str) -> Work | None:
        data = await self._get_json(f"{_META}/{external_id}")
        meta = (data or {}).get("metadata") or {}
        meta.setdefault("identifier", external_id)
        meta.setdefault("mediatype", (data or {}).get("mediatype"))
        work = self._work(meta)
        if work is None:
            return None
        work.assets = _extract_assets(external_id, (data or {}).get("files") or [])
        return work
