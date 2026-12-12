from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from ..models import Asset, Kind, Work
from .base import Connector

_API = "https://doaj.org/api"
_SEARCH = f"{_API}/search/articles"
_ID = re.compile(r"^[a-f0-9]{16,}$", re.IGNORECASE)


def _year(value: Any) -> int | None:
    match = re.search(r"\d{4}", str(value or ""))
    return int(match.group(0)) if match else None


class DoajConnector(Connector):
    id = "doaj"
    kinds = (Kind.paper,)
    description = "DOAJ open-access journal articles"

    @staticmethod
    def _work(result: dict[str, Any]) -> Work | None:
        bib = result.get("bibjson") or {}
        title = (bib.get("title") or "").strip()
        if not title:
            return None
        authors = [
            entry.get("name")
            for entry in bib.get("author") or []
            if isinstance(entry, dict) and entry.get("name")
        ]
        journal = bib.get("journal")
        if not isinstance(journal, dict):
            journal = {}
        identifiers: dict[str, str] = {}
        doi = None
        first_issn = None
        for identifier in bib.get("identifier") or []:
            if not isinstance(identifier, dict):
                continue
            kind = identifier.get("type")
            value = identifier.get("id")
            if not value:
                continue
            if kind == "doi":
                doi = value
                identifiers["doi"] = value
            elif kind in {"pissn", "eissn"} and first_issn is None:
                first_issn = value
        if first_issn:
            identifiers["issn"] = first_issn
        if result.get("id"):
            identifiers["doaj"] = str(result["id"])
        assets: list[Asset] = []
        source_url = None
        for link in bib.get("link") or []:
            if not isinstance(link, dict):
                continue
            url = link.get("url")
            if not url:
                continue
            source_url = source_url or url
            if url.lower().endswith(".pdf"):
                assets.append(Asset(format="pdf", url=url))
        if not source_url and doi:
            source_url = f"https://doi.org/{doi}"
        subjects = [
            entry.get("term")
            for entry in bib.get("subject") or []
            if isinstance(entry, dict) and entry.get("term")
        ]
        subjects += [str(keyword) for keyword in bib.get("keywords") or []][:10]
        return Work(
            id=f"doaj:{result.get('id') or doi or title}",
            source="doaj",
            kind=Kind.paper,
            title=title,
            authors=authors,
            year=_year(bib.get("year")),
            language=((journal.get("language") or [None])[0]),
            publisher=journal.get("publisher"),
            series=journal.get("title"),
            description=(bib.get("abstract") or "").strip() or None,
            subjects=subjects[:20],
            identifiers=identifiers,
            assets=assets,
            source_url=source_url,
            license="open-access",
            raw=result,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        if not query.strip():
            return []
        page_size = min(max(limit, 1), 100)
        page = offset // page_size + 1
        start = offset % page_size
        data = await self._get_json(
            f"{_SEARCH}/{quote(query, safe='')}",
            params={"page": page, "pageSize": page_size},
        )
        results = (data or {}).get("results")
        works = [self._work(item) for item in results or [] if isinstance(item, dict)]
        found = [work for work in works if work is not None]
        return found[start : start + limit][:limit]

    async def detail(self, external_id: str) -> Work | None:
        if not external_id:
            return None
        if _ID.fullmatch(external_id):
            data = await self._get_json(f"{_API}/articles/{external_id}")
            return self._work(data) if isinstance(data, dict) else None
        data = await self._get_json(
            f"{_SEARCH}/{quote('doi:' + external_id, safe='')}",
            params={"pageSize": 1},
        )
        results = (data or {}).get("results")
        return (
            self._work(results[0])
            if isinstance(results, list) and results and isinstance(results[0], dict)
            else None
        )
