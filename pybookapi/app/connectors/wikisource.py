from __future__ import annotations

from typing import Any

from ..config import settings
from ..models import Asset, Kind, Work
from .base import Connector

_API = "https://en.wikisource.org/w/api.php"
_PROP = "extracts|pageimages|info"
_CONTACT = "https://example.com/pybookapi"


def _headers() -> dict[str, str]:
    contact = settings.contact_email or _CONTACT
    return {
        "User-Agent": f"Mozilla/5.0 (compatible; pybookapi/1.0; +{contact})",
        "Accept": "application/json",
    }


class WikisourceConnector(Connector):
    id = "wikisource"
    kinds = (Kind.book,)
    description = "Wikisource public-domain texts via the MediaWiki API"

    @staticmethod
    def _work(page: dict[str, Any]) -> Work | None:
        page_id = page.get("pageid")
        title = (page.get("title") or "").strip()
        if page_id is None or not title:
            return None
        url = page.get("fullurl")
        assets = [Asset(format="html", url=url)] if url else []
        return Work(
            id=f"wikisource:{page_id}",
            source="wikisource",
            kind=Kind.book,
            title=title,
            language=page.get("pagelanguage"),
            cover=(page.get("thumbnail") or {}).get("source"),
            description=(page.get("extract") or "").strip() or None,
            identifiers={"wikisource": str(page_id)},
            assets=assets,
            source_url=url,
            license="public-domain",
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        if not query.strip():
            return []
        data = await self._get_json(
            _API,
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": query,
                "gsrnamespace": 0,
                "gsrlimit": min(max(limit, 1), 50),
                "gsroffset": offset,
                "prop": _PROP,
                "explaintext": 1,
                "exchars": 600,
                "piprop": "thumbnail",
                "pithumbsize": 400,
                "inprop": "url",
                "format": "json",
                "formatversion": 2,
            },
            headers=_headers(),
        )
        payload = (data or {}).get("query")
        pages = payload.get("pages") if isinstance(payload, dict) else None
        pages = [page for page in pages or [] if isinstance(page, dict)]
        pages.sort(key=lambda page: page.get("index", 0))
        works = [self._work(page) for page in pages]
        return [work for work in works if work is not None][:limit]

    async def detail(self, external_id: str) -> Work | None:
        if not external_id:
            return None
        params: dict[str, Any] = {
            "action": "query",
            "prop": _PROP,
            "explaintext": 1,
            "exchars": 4000,
            "piprop": "thumbnail",
            "pithumbsize": 400,
            "inprop": "url",
            "format": "json",
            "formatversion": 2,
        }
        if external_id.isdigit():
            params["pageids"] = external_id
        else:
            params["titles"] = external_id
        data = await self._get_json(_API, params=params, headers=_headers())
        payload = (data or {}).get("query")
        pages = payload.get("pages") if isinstance(payload, dict) else None
        for page in pages or []:
            if not isinstance(page, dict):
                continue
            if page.get("pageid") is not None:
                return self._work(page)
        return None
