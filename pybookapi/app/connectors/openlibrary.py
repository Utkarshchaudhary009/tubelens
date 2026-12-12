from __future__ import annotations

from typing import Any

from ..models import Kind, Work
from ._util import normalize_isbn, slugify, title_rank, year_of
from .base import Connector, ConnectorError

_SEARCH = "https://openlibrary.org/search.json"
_WORK = "https://openlibrary.org"
_SUBJECT_SLUGS = {
    "self-help": "self-help",
    "finance": "personal_finance",
    "business": "business",
    "fantasy": "science_fiction",
    "technology": "computer_science",
    "comics": "comics",
    "classics": "classics",
    "philosophy": "philosophy",
    "history": "history",
    "science": "science",
    "mathematics": "mathematics",
    "fiction": "fiction",
}


class OpenLibraryConnector(Connector):
    id = "openlibrary"
    kinds = (Kind.book,)
    description = "Open Library metadata, covers and archive.org borrow links"

    @staticmethod
    def _work(doc: dict[str, Any]) -> Work | None:
        key = doc.get("key")
        if not key:
            edition = (doc.get("edition_key") or [None])[0]
            if not edition:
                return None
            key = f"/books/{edition}"
        authors = list(doc.get("author_name") or [])
        if not authors and isinstance(doc.get("authors"), list):
            authors = [
                str(entry["name"])
                for entry in doc["authors"]
                if isinstance(entry, dict) and entry.get("name")
            ]
        isbns = [str(value) for value in (doc.get("isbn") or [])]
        publishers = doc.get("publisher") or []
        if isinstance(publishers, str):
            publishers = [publishers]
        series = doc.get("series") or []
        if isinstance(series, str):
            series = [series]
        pages = doc.get("number_of_pages_median") or doc.get("number_of_pages")
        if isinstance(pages, list):
            pages = pages[0] if pages else None
        try:
            pages = int(pages) if pages is not None else None
        except (TypeError, ValueError):
            pages = None
        cover_id = doc.get("cover_i") or doc.get("cover_id")
        identifiers: dict[str, str] = {"openlibrary": key.lstrip("/")}
        if isbns:
            identifiers["isbn"] = isbns[0]
        if doc.get("lccn"):
            identifiers["lccn"] = str(doc["lccn"][0])
        if doc.get("oclc"):
            identifiers["oclc"] = str(doc["oclc"][0])
        raw_ia = doc.get("ia")
        archive_ids = (
            [raw_ia]
            if isinstance(raw_ia, str)
            else list(raw_ia or [])
        )
        if archive_ids:
            identifiers["archive"] = str(archive_ids[0])
        return Work(
            id=f"openlibrary:{key.lstrip('/')}",
            source="openlibrary",
            kind=Kind.book,
            title=doc.get("title") or "Untitled",
            authors=authors,
            year=year_of(str(doc.get("first_publish_year") or "")),
            language=(doc.get("language") or [None])[0],
            publisher=(publishers[0] if publishers else None),
            pages=pages,
            series=(series[0] if series else None),
            isbn=isbns[:10],
            cover=(
                f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg"
                if cover_id
                else None
            ),
            subjects=list(doc.get("subject") or [])[:20],
            identifiers=identifiers,
            assets=[],
            source_url=f"{_WORK}{key}",
            license="metadata",
            raw=doc,
        )

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        fetch = min(max((offset + limit) * 4, 20), 100)
        isbn = normalize_isbn(query)
        params: dict[str, Any] = {
            "limit": fetch,
            "page": 1,
            "fields": (
                "key,title,author_name,first_publish_year,language,cover_i,"
                "isbn,ia,subject,lccn,oclc,edition_key,ebook_access,"
                "publisher,number_of_pages_median,series"
            ),
        }
        if isbn:
            params["isbn"] = isbn
        else:
            params["q"] = query
        data = await self._get_json(_SEARCH, params=params)
        works = [self._work(doc) for doc in data.get("docs", [])]
        ranked = [work for work in works if work is not None]
        ranked.sort(key=lambda work: (title_rank(work.title, query), len(work.title)))
        return ranked[offset : offset + limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        fields = (
            "key,title,author_name,first_publish_year,language,cover_i,"
            "isbn,ia,subject,lccn,oclc,edition_key,ebook_access,"
            "publisher,number_of_pages_median,series"
        )
        if category:
            slug = _SUBJECT_SLUGS.get(
                category.strip().lower(), slugify(category).replace("-", "_")
            )
            docs: list[dict[str, Any]] = []
            try:
                subj = await self._get_json(
                    f"{_WORK}/subjects/{slug}.json",
                    params={"limit": offset + limit},
                )
                docs = list((subj or {}).get("works") or [])
            except ConnectorError:
                docs = []
            if not docs:
                data = await self._get_json(
                    _SEARCH,
                    params={
                        "subject": category,
                        "sort": "editions",
                        "limit": offset + limit,
                        "fields": fields,
                    },
                )
                docs = data.get("docs", [])
        else:
            data = await self._get_json(
                f"{_WORK}/trending/now.json",
                params={"limit": offset + limit},
            )
            docs = data.get("works", [])
        works = [self._work(doc) for doc in docs]
        clean = [work for work in works if work is not None]
        return clean[offset : offset + limit]

    async def detail(self, external_id: str) -> Work | None:
        if external_id.startswith("works/"):
            data = await self._get_json(
                _SEARCH,
                params={
                    "q": f'key:"/{external_id}"',
                    "limit": 1,
                    "fields": (
                        "key,title,author_name,first_publish_year,language,cover_i,"
                        "isbn,ia,subject,lccn,oclc,edition_key,ebook_access,"
                        "publisher,number_of_pages_median,series"
                    ),
                },
            )
            docs = data.get("docs") or []
            if docs:
                return self._work(docs[0])
        data = await self._get_json(f"{_WORK}/{external_id}.json")
        data.setdefault("key", f"/{external_id}")
        return self._work(data)
