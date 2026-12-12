from __future__ import annotations

import asyncio
import posixpath
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..models import Asset, Kind, Work
from ._util import matches_all
from .base import Connector, ConnectorError

_BASE = "https://www.planetebook.com"
_FORMATS = (".epub", ".pdf", ".mobi", ".azw3")


class PlanetEbooksConnector(Connector):
    id = "planetebooks"
    kinds = (Kind.book,)
    description = "Planet eBooks public-domain classics (EPUB/PDF/MOBI)"

    def _parse_listing(self, html: str, query: str | None = None) -> list[Work]:
        soup = BeautifulSoup(html, "html.parser")
        works: list[Work] = []
        seen: set[str] = set()
        for heading in soup.select("h2.fusion-post-title, h2.entry-title, h2 a"):
            anchor = heading if heading.name == "a" else heading.find("a")
            if anchor is None or not anchor.get("href"):
                continue
            url = urljoin(_BASE + "/", anchor["href"])
            title = anchor.get_text(" ", strip=True)
            if not title or url in seen:
                continue
            if query and not matches_all(title, query):
                continue
            seen.add(url)
            works.append(
                Work(
                    id=f"planetebooks:{url}",
                    source="planetebooks",
                    kind=Kind.book,
                    title=title,
                    identifiers={"planetebooks": url},
                    source_url=url,
                    license="public-domain",
                )
            )
        return works

    async def _enrich(self, works: list[Work]) -> list[Work]:
        async def fill(work: Work) -> None:
            url = work.identifiers.get("planetebooks")
            if not url:
                return
            try:
                detailed = await self.detail(url)
            except ConnectorError:
                return
            if detailed is not None:
                work.assets = detailed.assets
                work.cover = work.cover or detailed.cover

        await asyncio.gather(*(fill(work) for work in works[:4]))
        return works

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        html = await self._get_text(_BASE + "/", params={"s": query})
        works = self._parse_listing(html, query)[offset : offset + limit]
        return await self._enrich(works)

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category:
            return await self.search(category, limit=limit, offset=offset)
        html = await self._get_text(_BASE + "/")
        works = self._parse_listing(html)[offset : offset + limit]
        return await self._enrich(works)

    async def detail(self, external_id: str) -> Work | None:
        if not external_id.startswith("http"):
            raise ConnectorError("planetebooks: detail id must be an absolute URL")
        html = await self._get_text(external_id)
        soup = BeautifulSoup(html, "html.parser")
        title_tag = (
            soup.select_one("h1.entry-title")
            or soup.select_one("h1")
            or soup.select_one("title")
        )
        title = title_tag.get_text(" ", strip=True) if title_tag else None
        if not title:
            return None
        assets: list[Asset] = []
        for anchor in soup.find_all("a", href=True):
            href = urljoin(external_id, anchor["href"])
            path = posixpath.basename(href.split("?", 1)[0]).lower()
            for fmt in _FORMATS:
                if path.endswith(fmt):
                    assets.append(Asset(format=fmt.lstrip("."), url=href))
                    break
        cover = None
        meta = soup.find("meta", attrs={"property": "og:image"})
        if meta and meta.get("content"):
            cover = urljoin(external_id, meta["content"])
        return Work(
            id=f"planetebooks:{external_id}",
            source="planetebooks",
            kind=Kind.book,
            title=title,
            cover=cover,
            identifiers={"planetebooks": external_id},
            assets=assets,
            source_url=external_id,
            license="public-domain",
        )
