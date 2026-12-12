from __future__ import annotations

from typing import Any

from ..models import Kind, Work
from ._util import matches_all
from .base import Connector

_API = "https://api.mangadex.org"
_COVERS = "https://uploads.mangadex.org/covers"


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for lang in ("en", "ja", "ja-ro"):
            if value.get(lang):
                return value[lang]
        for candidate in value.values():
            if candidate:
                return candidate
    return None


class MangaDexConnector(Connector):
    id = "mangadex"
    kinds = (Kind.comics,)
    description = "MangaDex manga catalog (cover art + metadata)"

    @staticmethod
    def _work(item: dict[str, Any]) -> Work:
        attributes = item.get("attributes") or {}
        manga_id = item.get("id") or ""
        relationships = item.get("relationships") or []
        authors: list[str] = []
        cover_file: str | None = None
        for relationship in relationships:
            rel_type = relationship.get("type")
            rel_attrs = relationship.get("attributes") or {}
            if rel_type == "cover_art" and rel_attrs.get("fileName"):
                cover_file = rel_attrs["fileName"]
            elif rel_type in {"author", "artist"} and rel_attrs.get("name"):
                authors.append(rel_attrs["name"])
        tags = [
            _text((tag.get("attributes") or {}).get("name"))
            for tag in attributes.get("tags") or []
        ]
        cover = (
            f"{_COVERS}/{manga_id}/{cover_file}.512.jpg" if cover_file else None
        )
        return Work(
            id=f"mangadex:{manga_id}",
            source="mangadex",
            kind=Kind.comics,
            title=_text(attributes.get("title")) or "Untitled",
            authors=authors,
            year=attributes.get("year"),
            language=attributes.get("originalLanguage"),
            cover=cover,
            description=_text(attributes.get("description")),
            subjects=[tag for tag in tags if tag],
            identifiers={"mangadex": manga_id},
            source_url=f"https://mangadex.org/title/{manga_id}",
            license="mangadex-terms",
            raw=item,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        data = await self._get_json(
            f"{_API}/manga",
            params={
                "title": query,
                "limit": min(limit, 100),
                "offset": offset,
                "includes[]": ["cover_art", "author", "artist"],
            },
        )
        works = [self._work(item) for item in data.get("data", [])]
        found = [
            work
            for work in works
            if matches_all(f"{work.title} {' '.join(work.authors)}", query)
        ]
        return found[offset : offset + limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category and category.lower() not in {"comics", "manga"}:
            return await self.search(category, limit=limit, offset=offset)
        data = await self._get_json(
            f"{_API}/manga",
            params={
                "limit": min(limit, 100),
                "offset": offset,
                "order[followedCount]": "desc",
                "includes[]": ["cover_art", "author", "artist"],
            },
        )
        return [self._work(item) for item in data.get("data", [])][:limit]

    async def detail(self, external_id: str) -> Work | None:
        data = await self._get_json(
            f"{_API}/manga/{external_id}",
            params={"includes[]": ["cover_art", "author", "artist"]},
        )
        item = data.get("data")
        return self._work(item) if item else None
