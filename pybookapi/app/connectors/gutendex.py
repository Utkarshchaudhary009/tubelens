from __future__ import annotations

import re
from typing import Any
from xml.etree import ElementTree as ET

from ..models import Asset, Kind, Work
from ._util import attr_links, child_text, localname
from .base import Connector, ConnectorError

_FORMAT_MAP = {
    "application/epub+zip": "epub",
    "application/x-mobipocket-ebook": "mobi",
    "text/html": "html",
    "text/plain; charset=utf-8": "txt",
    "text/plain": "txt",
    "image/jpeg": "jpg",
}
_OPDS_SEARCH = "https://www.gutenberg.org/ebooks/search.opds/"
_GUTENBERG = "https://www.gutenberg.org"
_ID_RE = re.compile(r"/ebooks/(\d+)\.opds\b")
_OPDS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.8",
}


class GutendexConnector(Connector):
    id = "gutendex"
    kinds = (Kind.book,)
    description = "Project Gutenberg catalog (EPUB, MOBI, TXT)"
    base = "https://gutendex.com/books"

    @staticmethod
    def _work(item: dict[str, Any]) -> Work:
        formats = item.get("formats") or {}
        assets: list[Asset] = []
        cover: str | None = None
        for mime, url in formats.items():
            if not url:
                continue
            fmt = _FORMAT_MAP.get(mime, mime.split("/")[-1])
            if fmt == "jpg":
                cover = cover or url
                continue
            if fmt in {"epub", "mobi", "txt"}:
                assets.append(Asset(format=fmt, url=url))
        langs = item.get("languages") or []
        authors = [a.get("name") for a in item.get("authors") or [] if a.get("name")]
        return Work(
            id=f"gutendex:{item.get('id')}",
            source="gutendex",
            kind=Kind.book,
            title=item.get("title") or "Untitled",
            authors=authors,
            language=langs[0] if langs else None,
            cover=cover,
            subjects=item.get("subjects") or [],
            identifiers={"gutenberg": str(item.get("id"))},
            assets=assets,
            source_url=f"{_GUTENBERG}/ebooks/{item.get('id')}",
            license="public-domain",
            raw=item,
        )

    @staticmethod
    def _opds_assets(gid: str) -> list[Asset]:
        return [
            Asset(format="epub", url=f"{_GUTENBERG}/ebooks/{gid}.epub3.images"),
            Asset(format="mobi", url=f"{_GUTENBERG}/ebooks/{gid}.kf8.images"),
            Asset(format="txt", url=f"{_GUTENBERG}/ebooks/{gid}.txt.utf-8"),
        ]

    @classmethod
    def _opds_entry(cls, entry: ET.Element) -> Work | None:
        entry_id = child_text(entry, "id") or ""
        match = _ID_RE.search(entry_id)
        if not match:
            for _, _, href in attr_links(entry):
                match = _ID_RE.search(href)
                if match:
                    break
        if not match:
            return None
        gid = match.group(1)
        title = child_text(entry, "title")
        if not title:
            return None
        author_text = (child_text(entry, "content") or "").strip()
        authors = [author_text] if author_text else []
        return Work(
            id=f"gutendex:{gid}",
            source="gutendex",
            kind=Kind.book,
            title=title,
            authors=authors,
            cover=f"{_GUTENBERG}/cache/epub/{gid}/pg{gid}.cover.medium.jpg",
            identifiers={"gutenberg": gid},
            assets=cls._opds_assets(gid),
            source_url=f"{_GUTENBERG}/ebooks/{gid}",
            license="public-domain",
        )

    async def _opds_search(
        self,
        query: str,
        *,
        limit: int,
        offset: int,
        sort_order: str | None = None,
    ) -> list[Work]:
        ident = query.strip()
        if ident.isdigit() and len(ident) <= 6:
            work = await self._opds_detail(ident)
            return [work] if work else []
        params: dict[str, Any] = {"start_index": offset + 1}
        if query:
            params["query"] = query
        if sort_order:
            params["sort_order"] = sort_order
        root = await self._get_xml(
            _OPDS_SEARCH,
            params=params,
            headers=_OPDS_HEADERS,
        )
        works: list[Work] = []
        for entry in root:
            if localname(entry.tag) != "entry":
                continue
            work = self._opds_entry(entry)
            if work is not None:
                works.append(work)
        return works[:limit]

    async def _opds_detail(self, external_id: str) -> Work | None:
        gid = external_id.strip()
        if not gid.isdigit():
            return None
        root = await self._get_xml(
            f"{_GUTENBERG}/ebooks/{gid}.opds", headers=_OPDS_HEADERS
        )
        raw_title = child_text(root, "title") or f"Project Gutenberg #{gid}"
        title = raw_title
        authors: list[str] = []
        for entry in root:
            if localname(entry.tag) == "entry":
                entry_title = child_text(entry, "title")
                if entry_title:
                    title = entry_title
                break
        if " by " in raw_title and title != raw_title:
            _, _, author_part = raw_title.partition(" by ")
            if author_part.strip():
                authors = [author_part.strip()]
        return Work(
            id=f"gutendex:{gid}",
            source="gutendex",
            kind=Kind.book,
            title=title,
            authors=authors,
            cover=f"{_GUTENBERG}/cache/epub/{gid}/pg{gid}.cover.medium.jpg",
            identifiers={"gutenberg": gid},
            assets=self._opds_assets(gid),
            source_url=f"{_GUTENBERG}/ebooks/{gid}",
            license="public-domain",
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        ident = query.strip()
        try:
            if ident.isdigit() and len(ident) <= 6:
                data = await self._get_json(self.base, params={"ids": ident})
            else:
                data = await self._get_json(
                    self.base,
                    params={"search": query, "page": offset // max(limit, 1) + 1},
                )
            return [self._work(item) for item in data.get("results", [])][:limit]
        except ConnectorError:
            return await self._opds_search(query, limit=limit, offset=offset)

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        try:
            params: dict[str, Any] = {"page": offset // max(limit, 1) + 1}
            if category:
                params["topic"] = category
            data = await self._get_json(self.base, params=params)
            return [self._work(item) for item in data.get("results", [])][:limit]
        except ConnectorError:
            opds_query = f"subject:{category}" if category else ""
            return await self._opds_search(
                opds_query, limit=limit, offset=offset, sort_order="downloads"
            )

    async def detail(self, external_id: str) -> Work | None:
        try:
            data = await self._get_json(f"{self.base}/{external_id}/")
            return self._work(data)
        except ConnectorError:
            return await self._opds_detail(external_id)
