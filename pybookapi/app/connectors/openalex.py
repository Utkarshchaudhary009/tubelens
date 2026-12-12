from __future__ import annotations

from typing import Any

from ..config import settings
from ..models import Asset, Kind, Work
from ._util import extract_doi
from .base import Connector

_API = "https://api.openalex.org/works"


def _abstract(inverted: dict[str, list[int]] | None) -> str | None:
    if not inverted:
        return None
    words: list[tuple[int, str]] = []
    for word, positions in inverted.items():
        for position in positions:
            words.append((position, word))
    if not words:
        return None
    words.sort()
    return " ".join(word for _, word in words)[:4000]


class OpenAlexConnector(Connector):
    id = "openalex"
    kinds = (Kind.paper,)
    description = "OpenAlex scholarly works with open-access PDF links"

    @staticmethod
    def _work(item: dict[str, Any]) -> Work:
        work_id = (item.get("id") or "").rsplit("/", 1)[-1]
        authors = [
            authorship.get("author", {}).get("display_name")
            for authorship in item.get("authorships") or []
        ]
        authors = [name for name in authors if name]
        assets: list[Asset] = []
        best = item.get("best_oa_location") or {}
        pdf_url = best.get("pdf_url") or (item.get("open_access") or {}).get("oa_url")
        if pdf_url:
            assets.append(Asset(format="pdf", url=pdf_url))
        topics = [
            topic.get("display_name")
            for topic in item.get("topics") or []
            if topic.get("display_name")
        ]
        doi = item.get("doi")
        if doi:
            doi = doi.removeprefix("https://doi.org/")
        return Work(
            id=f"openalex:{work_id}",
            source="openalex",
            kind=Kind.paper,
            title=item.get("display_name") or item.get("title") or "Untitled",
            authors=authors,
            year=item.get("publication_year"),
            language=item.get("language"),
            description=_abstract(item.get("abstract_inverted_index")),
            subjects=topics[:20],
            identifiers={
                "openalex": work_id,
                **({"doi": doi} if doi else {}),
            },
            assets=assets,
            source_url=item.get("id"),
            license=(item.get("open_access") or {}).get("oa_status") or "open-access",
            raw=item,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        params: dict[str, Any] = {}
        if settings.contact_email:
            params["mailto"] = settings.contact_email
        doi = extract_doi(query)
        if doi:
            data = await self._get_json(f"{_API}/doi:{doi}", params=params or None)
            return [self._work(data)] if data else []
        page = offset // max(limit, 1) + 1
        params.update({"search": query, "per-page": limit, "page": page})
        data = await self._get_json(_API, params=params)
        return [self._work(item) for item in data.get("results", [])][:limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        page = offset // max(limit, 1) + 1
        params: dict[str, Any] = {
            "filter": "is_oa:true",
            "sort": "cited_by_count:desc",
            "per-page": limit,
            "page": page,
        }
        if category:
            params["search"] = category
        if settings.contact_email:
            params["mailto"] = settings.contact_email
        data = await self._get_json(_API, params=params)
        return [self._work(item) for item in data.get("results", [])][:limit]

    async def detail(self, external_id: str) -> Work | None:
        params = {"mailto": settings.contact_email} if settings.contact_email else None
        data = await self._get_json(f"{_API}/{external_id}", params=params)
        return self._work(data) if data else None
