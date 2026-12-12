from __future__ import annotations

from typing import Any

from ..config import settings
from ..models import Kind, Work
from ._util import normalize_isbn, year_of
from .base import Connector

_API = "https://www.googleapis.com/books/v1/volumes"


class GoogleBooksConnector(Connector):
    id = "googlebooks"
    kinds = (Kind.book,)
    description = "Google Books metadata, covers and preview links"

    @staticmethod
    def _work(item: dict[str, Any]) -> Work:
        info = item.get("volumeInfo") or {}
        access = item.get("accessInfo") or {}
        identifiers: dict[str, str] = {"googlebooks": item.get("id") or ""}
        isbns: list[str] = []
        for identifier in info.get("industryIdentifiers") or []:
            kind = identifier.get("type", "").lower()
            value = identifier.get("identifier", "")
            if kind in {"isbn_13", "isbn_10"} and value:
                identifiers["isbn"] = value
                isbns.append(value)
        image = ((info.get("imageLinks") or {}).get("thumbnail")) or None
        if image and image.startswith("http://"):
            image = "https://" + image[len("http://") :]
        return Work(
            id=f"googlebooks:{item.get('id')}",
            source="googlebooks",
            kind=Kind.book,
            title=info.get("title") or "Untitled",
            authors=list(info.get("authors") or []),
            year=year_of(info.get("publishedDate")),
            language=info.get("language"),
            publisher=info.get("publisher"),
            pages=info.get("pageCount"),
            isbn=isbns,
            cover=image,
            description=info.get("description"),
            subjects=list(info.get("categories") or [])[:20],
            identifiers=identifiers,
            source_url=info.get("infoLink") or info.get("previewLink"),
            license=(
                "public-domain"
                if access.get("publicDomain")
                else "preview"
            ),
            raw=item,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        isbn = normalize_isbn(query)
        params: dict[str, Any] = {
            "q": f"isbn:{isbn}" if isbn else query,
            "startIndex": offset,
            "maxResults": min(limit, 40),
            "printType": "books",
        }
        if settings.google_books_key:
            params["key"] = settings.google_books_key
        data = await self._get_json(_API, params=params)
        return [self._work(item) for item in data.get("items", [])][:limit]

    async def detail(self, external_id: str) -> Work | None:
        params = {"key": settings.google_books_key} if settings.google_books_key else None
        data = await self._get_json(f"{_API}/{external_id}", params=params)
        return self._work(data) if data else None
