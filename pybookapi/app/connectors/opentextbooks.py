from __future__ import annotations

import asyncio
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from ..models import Kind, Work
from ._util import attr_links, child_text, find_children, first_child, localname
from .base import Connector

_BASE = "https://open.umn.edu/opentextbooks/textbooks"
_PAGE_SIZE = 10
_MAX_PAGES = 5


def _slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


class OpenTextbooksConnector(Connector):
    id = "opentextbooks"
    kinds = (Kind.book,)
    description = "Open Textbook Library textbooks (openly licensed)"

    @staticmethod
    def _work(entry: ET.Element) -> Work | None:
        title = child_text(entry, "title")
        entry_id = child_text(entry, "id") or ""
        if not title or not entry_id:
            return None
        slug = _slug(entry_id)
        source_url = None
        for rel, mime, href in attr_links(entry):
            if rel == "alternate":
                source_url = href
                break
        authors = []
        for author in find_children(entry, "author"):
            name = child_text(author, "name")
            if name and name.lower() != "open textbook library":
                authors.append(name)
        cover = None
        description = None
        content = first_child(entry, "content")
        if content is not None:
            raw = "".join(content.itertext()).strip()
            if raw:
                fragment = BeautifulSoup(raw, "html.parser")
                image = fragment.find("img")
                if image and image.get("src"):
                    cover = image["src"]
                description = " ".join(fragment.get_text(" ", strip=True).split()) or None
        return Work(
            id=f"opentextbooks:{slug}",
            source="opentextbooks",
            kind=Kind.book,
            title=title,
            authors=authors,
            publisher="Open Textbook Library",
            cover=cover,
            description=description,
            identifiers={"opentextbooks": slug},
            assets=[],
            source_url=source_url,
            license="open-access",
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        if not query.strip():
            return []
        first_page = offset // _PAGE_SIZE + 1
        pages = min(
            max((offset % _PAGE_SIZE + limit + _PAGE_SIZE - 1) // _PAGE_SIZE, 1),
            _MAX_PAGES,
        )
        roots = await asyncio.gather(
            *(
                self._get_xml(
                    _BASE,
                    params={"q": query, "page": number},
                    headers={"Accept": "application/atom+xml"},
                )
                for number in range(first_page, first_page + pages)
            )
        )
        works: list[Work] = []
        seen: set[str] = set()
        for root in roots:
            for entry in root:
                if localname(entry.tag) != "entry":
                    continue
                work = self._work(entry)
                if work is None or work.id in seen:
                    continue
                seen.add(work.id)
                works.append(work)
        start = offset % _PAGE_SIZE
        return works[start : start + limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category:
            return await self.search(category, limit=limit, offset=offset)
        page = offset // _PAGE_SIZE + 1
        root = await self._get_xml(
            _BASE,
            params={"page": page},
            headers={"Accept": "application/atom+xml"},
        )
        works = [
            work
            for entry in root
            if localname(entry.tag) == "entry"
            for work in (self._work(entry),)
            if work is not None
        ]
        start = offset % _PAGE_SIZE
        return works[start : start + limit]

    async def detail(self, external_id: str) -> Work | None:
        url = external_id if external_id.startswith("http") else f"{_BASE}/{external_id}"
        html = await self._get_text(url, headers={"Accept": "text/html"})
        soup = BeautifulSoup(html, "html.parser")
        heading = soup.select_one("h1")
        title = heading.get_text(" ", strip=True) if heading else None
        if not title:
            return None
        image = soup.find("meta", attrs={"property": "og:image"})
        meta = soup.find("meta", attrs={"name": "description"})
        slug = _slug(url)
        return Work(
            id=f"opentextbooks:{slug}",
            source="opentextbooks",
            kind=Kind.book,
            title=title,
            publisher="Open Textbook Library",
            cover=image.get("content") if image else None,
            description=(meta.get("content") if meta else None),
            identifiers={"opentextbooks": slug},
            assets=[],
            source_url=url,
            license="open-access",
        )
