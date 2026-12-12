from __future__ import annotations

from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ..models import Asset, Kind, Work
from ._util import matches_all
from .base import Connector

_BASE = "https://librivox.org"
_SEARCH = f"{_BASE}/advanced_search"
_AJAX = {
    "X-Requested-With": "XMLHttpRequest",
    "Referer": f"{_BASE}/search",
}


def _first_string(anchor) -> str:  # type: ignore[no-untyped-def]
    text = anchor.find(string=True)
    return (text or anchor.get_text(" ", strip=True)).strip()


class LibriVoxConnector(Connector):
    id = "librivox"
    kinds = (Kind.audiobook,)
    description = "LibriVox public-domain audiobooks (mp3 zip + cover art)"

    @staticmethod
    def _search_work(item) -> Work | None:  # type: ignore[no-untyped-def]
        title_link = item.select_one("h3 a")
        if title_link is None or not title_link.get("href"):
            return None
        url = title_link["href"]
        slug = urlparse(url).path.strip("/") or title_link.get_text(" ", strip=True)
        cover_tag = item.select_one(".book-cover img")
        authors = [
            _first_string(anchor)
            for anchor in item.select(".book-author a")
            if _first_string(anchor)
        ]
        meta = item.select_one(".book-meta")
        meta_parts = (
            [part.strip() for part in meta.get_text(" ", strip=True).split("|")]
            if meta
            else []
        )
        language = meta_parts[-1] if meta_parts else None
        assets: list[Asset] = []
        download = item.select_one(".download-btn a[href]")
        if download:
            assets.append(Asset(format="mp3", url=download["href"]))
        return Work(
            id=f"librivox:{slug}",
            source="librivox",
            kind=Kind.audiobook,
            title=title_link.get_text(" ", strip=True),
            authors=authors,
            language=language,
            cover=cover_tag.get("src") if cover_tag else None,
            identifiers={"librivox": slug},
            assets=assets,
            source_url=url,
            license="public-domain",
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        page = offset // max(limit, 1) + 1
        data = await self._get_json(
            _SEARCH,
            params={
                "q": query,
                "search_form": "advanced",
                "search_page": page,
                "search_category": "title",
                "search_order": "alpha",
                "project_type": "either",
            },
            headers=_AJAX,
        )
        results = data.get("results")
        if not isinstance(results, str) or "catalog-result" not in results:
            return []
        soup = BeautifulSoup(results, "html.parser")
        works = [self._search_work(item) for item in soup.select("li.catalog-result")]
        found = [
            work
            for work in works
            if work is not None
            and matches_all(f"{work.title} {' '.join(work.authors)}", query)
        ]
        return found[offset : offset + limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category:
            return await self.search(category, limit=limit, offset=offset)
        data = await self._get_json(
            f"{_BASE}/api/feed/audiobooks",
            params={"limit": limit, "offset": offset, "format": "json"},
        )
        works: list[Work] = []
        for book in (data or {}).get("books") or []:
            title = book.get("title")
            source_url = book.get("url_librivox")
            if not title or not source_url:
                continue
            slug = urlparse(source_url).path.strip("/") or str(book.get("id") or title)
            authors = [
                " ".join(
                    part
                    for part in (author.get("first_name"), author.get("last_name"))
                    if part
                ).strip()
                for author in book.get("authors") or []
                if isinstance(author, dict)
            ]
            assets: list[Asset] = []
            if book.get("url_zip_file"):
                assets.append(Asset(format="mp3", url=book["url_zip_file"]))
            desc_raw = book.get("description")
            desc = (
                BeautifulSoup(desc_raw, "html.parser").get_text(" ", strip=True)
                if desc_raw
                else None
            )
            works.append(
                Work(
                    id=f"librivox:{slug}",
                    source="librivox",
                    kind=Kind.audiobook,
                    title=title,
                    authors=[name for name in authors if name],
                    language=book.get("language"),
                    description=desc,
                    identifiers={"librivox": slug},
                    assets=assets,
                    source_url=source_url,
                    license="public-domain",
                )
            )
        return works[:limit]

    async def detail(self, external_id: str) -> Work | None:
        url = external_id if external_id.startswith("http") else f"{_BASE}/{external_id.strip('/')}/"
        html = await self._get_text(url)
        soup = BeautifulSoup(html, "html.parser")
        headings = soup.select("h1")
        if not headings:
            return None
        title = headings[-1].get_text(" ", strip=True)
        if not title or title.lower() in {"menu", "librivox"}:
            return None
        authors = [
            _first_string(anchor)
            for anchor in soup.select(".book-page-author a")
            if _first_string(anchor)
        ]
        description = soup.select_one(".description, .book-description")
        cover_tag = soup.select_one('img[src*="archive.org"]')
        assets: list[Asset] = []
        for anchor in soup.select('a[href$=".zip"]'):
            assets.append(Asset(format="mp3", url=anchor["href"]))
        return Work(
            id=f"librivox:{urlparse(url).path.strip('/')}",
            source="librivox",
            kind=Kind.audiobook,
            title=title,
            authors=authors,
            cover=cover_tag.get("src") if cover_tag else None,
            description=(
                description.get_text(" ", strip=True) if description else None
            ),
            identifiers={"librivox": urlparse(url).path.strip("/")},
            assets=assets,
            source_url=url,
            license="public-domain",
        )
