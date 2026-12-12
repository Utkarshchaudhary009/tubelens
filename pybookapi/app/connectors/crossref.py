from __future__ import annotations

import html
import re
from typing import Any

from ..config import settings
from ..models import Asset, Kind, Work
from ._util import extract_doi
from .base import Connector

_API = "https://api.crossref.org/works"
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

_BOOK_TYPES = {
    "book",
    "monograph",
    "edited-book",
    "reference-book",
    "book-set",
    "book-series",
}
_PAPER_TYPES = {
    "journal-article",
    "proceedings-article",
    "posted-content",
    "report",
    "dissertation",
    "reference-entry",
    "book-chapter",
    "peer-review",
    "standard",
    "dataset",
}


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = html.unescape(_TAG.sub(" ", value))
    value = _WS.sub(" ", value).strip()
    return value or None


def _first(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _year(*dates: Any) -> int | None:
    for date in dates:
        parts = ((date or {}).get("date-parts") or [[None]])[0]
        if parts and parts[0]:
            try:
                return int(parts[0])
            except (TypeError, ValueError):
                continue
    return None


class CrossrefConnector(Connector):
    id = "crossref"
    kinds = (Kind.paper, Kind.book)
    description = "Crossref DOI metadata for papers, book chapters and books"

    @staticmethod
    def _work(item: dict[str, Any]) -> Work | None:
        doi = _text(item.get("DOI"))
        if not doi:
            return None
        title = _text(_first(item.get("title")))
        if not title:
            return None
        authors: list[str] = []
        for author in item.get("author") or []:
            if not isinstance(author, dict):
                continue
            name = _text(author.get("name")) or " ".join(
                part
                for part in (
                    _text(author.get("given")),
                    _text(author.get("family")),
                )
                if part
            )
            if name:
                authors.append(name)
        entry_type = item.get("type") or ""
        if entry_type in _BOOK_TYPES:
            kind = Kind.book
        elif entry_type in _PAPER_TYPES:
            kind = Kind.paper
        else:
            kind = Kind.paper
        isbns = [str(value) for value in item.get("ISBN") or [] if value]
        identifiers: dict[str, str] = {"doi": doi, "crossref": doi}
        if isbns:
            identifiers["isbn"] = isbns[0]
        assets: list[Asset] = []
        for link in item.get("link") or []:
            if not isinstance(link, dict):
                continue
            url = link.get("URL")
            if not url:
                continue
            content_type = (link.get("content-type") or "").lower()
            if "pdf" in content_type or url.lower().endswith(".pdf"):
                assets.append(Asset(format="pdf", url=url))
        landing = f"https://doi.org/{doi}"
        license_url = None
        for entry in item.get("license") or []:
            if isinstance(entry, dict) and entry.get("URL"):
                license_url = entry["URL"]
                break
        container = _text(_first(item.get("container-title")))
        return Work(
            id=f"crossref:{doi}",
            source="crossref",
            kind=kind,
            title=title,
            authors=authors,
            year=_year(
                item.get("issued"),
                item.get("published-print"),
                item.get("published-online"),
                item.get("created"),
            ),
            publisher=_text(item.get("publisher")),
            series=container,
            isbn=isbns[:10],
            description=_text(item.get("abstract")),
            subjects=[str(value) for value in item.get("subject") or []][:20],
            identifiers=identifiers,
            assets=assets,
            source_url=_text(item.get("URL")) or landing,
            license=license_url or "metadata",
            raw=item,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        doi = extract_doi(query)
        if doi:
            work = await self.detail(doi)
            return [work] if work else []
        params: dict[str, Any] = {
            "query.bibliographic": query,
            "rows": min(max(limit, 1), 100),
            "offset": offset,
        }
        if settings.contact_email:
            params["mailto"] = settings.contact_email
        data = await self._get_json(_API, params=params)
        message = (data or {}).get("message")
        items = message.get("items") if isinstance(message, dict) else None
        works = [self._work(item) for item in items or []]
        return [work for work in works if work is not None][:limit]

    async def detail(self, external_id: str) -> Work | None:
        if not external_id:
            return None
        params = {"mailto": settings.contact_email} if settings.contact_email else None
        data = await self._get_json(f"{_API}/{external_id}", params=params)
        item = (data or {}).get("message")
        return self._work(item) if isinstance(item, dict) else None
