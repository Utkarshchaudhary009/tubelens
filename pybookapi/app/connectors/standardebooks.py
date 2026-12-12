from __future__ import annotations

import asyncio
import time
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from ..models import Asset, Kind, Work
from ._util import (
    attr_links,
    child_text,
    find_children,
    localname,
    matches_all,
    slugify,
)
from .base import Connector, ConnectorError

_BASE = "https://standardebooks.org"
_FEED = f"{_BASE}/feeds/opds"
_ACCEPT = "application/atom+xml, application/opds+json;q=0.9, */*;q=0.8"
_HTML_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
_FORMATS = {
    "application/epub+zip": "epub",
    "application/x-mobipocket-ebook": "mobi",
    "application/vnd.amazon.ebook": "azw3",
    "application/vnd.kobo.kepub+zip": "kepub",
}
_EXTENSIONS = {"epub", "mobi", "azw3", "kepub"}


def _format_of(href: str, mime: str) -> str:
    path = urlparse(href).path.lower()
    for extension in _EXTENSIONS:
        if path.endswith(f".{extension}"):
            return extension
    return _FORMATS[mime]


def _web_format(href: str) -> str | None:
    path = urlparse(href).path.lower()
    if path.endswith(".kepub.epub"):
        return "kepub"
    for extension in ("epub", "azw3", "mobi"):
        if path.endswith(f".{extension}"):
            return extension
    return None


class StandardEbooksConnector(Connector):
    id = "standardebooks"
    kinds = (Kind.book,)
    description = "Standard Ebooks catalog (high-quality public-domain EPUBs)"
    enabled = True

    def __init__(self, client) -> None:  # type: ignore[no-untyped-def]
        super().__init__(client)
        self._feed: list[Work] | None = None
        self._feed_at = 0.0
        self._feed_lock = asyncio.Lock()

    @staticmethod
    def _work(entry: ET.Element) -> Work | None:
        title = child_text(entry, "title")
        if not title:
            return None
        entry_id = child_text(entry, "id") or ""
        authors = [
            "".join(author.itertext()).strip()
            for author in find_children(entry, "author")
            if "".join(author.itertext()).strip()
        ]
        assets: list[Asset] = []
        cover: str | None = None
        for rel, mime, href in attr_links(entry):
            if mime in _FORMATS:
                assets.append(Asset(format=_format_of(href, mime), url=href))
            elif rel in {"http://opds-spec.org/image", "http://opds-spec.org/image/thumbnail"}:
                cover = cover or href
        return Work(
            id=f"standardebooks:{slugify(title)}-{entry_id.rsplit('/', 1)[-1]}",
            source="standardebooks",
            kind=Kind.book,
            title=title,
            authors=authors,
            cover=cover,
            description=child_text(entry, "summary") or child_text(entry, "content"),
            identifiers={"standardebooks": entry_id},
            assets=assets,
            source_url=entry_id or None,
            license="public-domain",
        )

    async def _load_feed(self) -> list[Work]:
        async with self._feed_lock:
            if self._feed is not None and time.monotonic() - self._feed_at < 3600:
                return self._feed
            resp = await self._get(_FEED, headers={"Accept": _ACCEPT})
            try:
                root = ET.fromstring(resp.text)
            except ET.ParseError as exc:
                raise ConnectorError(f"standardebooks: invalid OPDS feed: {exc}") from exc
            works: list[Work] = []
            for entry in root:
                if localname(entry.tag) != "entry":
                    continue
                work = self._work(entry)
                if work is not None:
                    works.append(work)
            if not works:
                raise ConnectorError("standardebooks: OPDS feed contained no entries")
            self._feed = works
            self._feed_at = time.monotonic()
            return works

    async def _web_search(
        self, query: str, *, limit: int, offset: int
    ) -> list[Work]:
        params = {"query": query} if query else None
        html = await self._get_text(
            f"{_BASE}/ebooks", params=params, headers=_HTML_HEADERS
        )
        soup = BeautifulSoup(html, "html.parser")
        works: list[Work] = []
        for item in soup.select("li[typeof*='Book']"):
            about = (item.get("about") or "").strip()
            if not about.startswith("/ebooks/"):
                continue
            slug = about.removeprefix("/ebooks/").strip("/")
            if not slug:
                continue
            title_el = item.select_one("p a[property='schema:url'] [property='schema:name']")
            if title_el is None:
                title_el = item.select_one("[property='schema:name']")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title:
                continue
            authors = [
                el.get_text(" ", strip=True)
                for el in item.select("[property='schema:author']")
                if el.get_text(" ", strip=True)
            ]
            if query and not matches_all(f"{title} {' '.join(authors)}", query):
                continue
            img = item.select_one("img[src]")
            cover = urljoin(_BASE, img["src"]) if img and img.get("src") else None
            file_slug = "_".join(slug.split("/"))
            epub_url = f"{_BASE}/ebooks/{slug}/downloads/{file_slug}.epub"
            works.append(
                Work(
                    id=f"standardebooks:{slug}",
                    source="standardebooks",
                    kind=Kind.book,
                    title=title,
                    authors=authors,
                    cover=cover,
                    identifiers={"standardebooks": f"{_BASE}/ebooks/{slug}"},
                    assets=[Asset(format="epub", url=epub_url)],
                    source_url=f"{_BASE}/ebooks/{slug}",
                    license="public-domain",
                )
            )
        return works[offset : offset + limit]

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        tokens = [token for token in query.lower().split() if token]
        try:
            feed = await self._load_feed()
        except ConnectorError:
            return await self._web_search(query, limit=limit, offset=offset)

        def matches(work: Work) -> bool:
            haystack = " ".join([work.title, *work.authors]).lower()
            return all(token in haystack for token in tokens)

        return [work for work in feed if matches(work)][offset : offset + limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category:
            return await self.search(category, limit=limit, offset=offset)
        try:
            feed = await self._load_feed()
            return feed[offset : offset + limit]
        except ConnectorError:
            return await self._web_search("", limit=limit, offset=offset)

    async def detail(self, external_id: str) -> Work | None:
        if self._feed is not None:
            for work in self._feed:
                if work.id == f"standardebooks:{external_id}":
                    return work
        slug = external_id.strip("/")
        if not slug:
            return None
        url = f"{_BASE}/ebooks/{slug}"
        html = await self._get_text(url, headers=_HTML_HEADERS)
        soup = BeautifulSoup(html, "html.parser")
        heading = soup.select_one("h1")
        title = heading.get_text(" ", strip=True) if heading else None
        if not title:
            return None
        authors = [
            el.get_text(" ", strip=True)
            for el in soup.select("[property='schema:author'] [property='schema:name'], [rel='author']")
            if el.get_text(" ", strip=True)
        ]
        cover_tag = soup.select_one("meta[property='og:image'], img[property='schema:image']")
        cover_raw = (
            cover_tag.get("content") or cover_tag.get("src")
            if cover_tag
            else None
        )
        cover = urljoin(_BASE, cover_raw) if cover_raw else None
        desc_tag = soup.select_one("meta[name='description'], #description")
        description = (
            desc_tag.get("content")
            if desc_tag and desc_tag.get("content")
            else (desc_tag.get_text(" ", strip=True) if desc_tag else None)
        )
        assets: list[Asset] = []
        seen_urls: set[str] = set()
        for link in soup.select("a[href*='/downloads/']"):
            href = urljoin(_BASE, link.get("href") or "")
            fmt = _web_format(href)
            if fmt and href not in seen_urls:
                seen_urls.add(href)
                assets.append(Asset(format=fmt, url=href))
        return Work(
            id=f"standardebooks:{slug}",
            source="standardebooks",
            kind=Kind.book,
            title=title,
            authors=list(dict.fromkeys(authors)),
            cover=cover,
            description=description,
            identifiers={"standardebooks": url},
            assets=assets,
            source_url=url,
            license="public-domain",
        )
