from __future__ import annotations

from xml.etree import ElementTree as ET

from ..models import Asset, Kind, Work
from ._util import (
    attr_links,
    child_text,
    extract_arxiv,
    find_children,
    localname,
    year_of,
)
from .base import Connector

_API = "https://export.arxiv.org/api/query"


class ArxivConnector(Connector):
    id = "arxiv"
    kinds = (Kind.paper,)
    description = "arXiv preprints via the official Atom API"

    @staticmethod
    def _work(entry: ET.Element) -> Work:
        raw_id = child_text(entry, "id") or ""
        external = raw_id.rsplit("/abs/", 1)[-1] or raw_id.rsplit("/", 1)[-1]
        authors = [
            "".join(author.itertext()).strip()
            for author in find_children(entry, "author")
            if "".join(author.itertext()).strip()
        ]
        assets: list[Asset] = []
        for rel, mime, href in attr_links(entry):
            if rel == "alternate":
                continue
            if mime == "application/pdf" or href.endswith(".pdf"):
                assets.append(Asset(format="pdf", url=href))
        categories = [
            child.get("term")
            for child in entry
            if localname(child.tag) == "category" and child.get("term")
        ]
        return Work(
            id=f"arxiv:{external}",
            source="arxiv",
            kind=Kind.paper,
            title=child_text(entry, "title") or "Untitled",
            authors=authors,
            year=year_of(child_text(entry, "published")),
            description=child_text(entry, "summary"),
            subjects=categories[:20],
            identifiers={"arxiv": external},
            assets=assets,
            source_url=raw_id,
            license="open-access",
        )

    @staticmethod
    def _entries(root: ET.Element) -> list[ET.Element]:
        return [child for child in root if localname(child.tag) == "entry"]

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        arxiv_id = extract_arxiv(query)
        if arxiv_id:
            root = await self._get_xml(
                _API, params={"id_list": arxiv_id, "max_results": limit}
            )
            return [self._work(entry) for entry in self._entries(root)][:limit]
        phrase = " ".join(query.replace('"', " ").split())
        root = await self._get_xml(
            _API,
            params={
                "search_query": f'all:"{phrase}"',
                "start": offset,
                "max_results": limit,
                "sortBy": "relevance",
            },
        )
        return [self._work(entry) for entry in self._entries(root)][:limit]

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        if category:
            phrase = " ".join(category.replace('"', " ").split())
            search_query = f'all:"{phrase}"'
        else:
            search_query = "cat:cs.AI OR cat:physics.pop-ph OR cat:math.GM"
        root = await self._get_xml(
            _API,
            params={
                "search_query": search_query,
                "start": offset,
                "max_results": limit,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            },
        )
        return [self._work(entry) for entry in self._entries(root)][:limit]

    async def detail(self, external_id: str) -> Work | None:
        root = await self._get_xml(_API, params={"id_list": external_id})
        entries = self._entries(root)
        return self._work(entries[0]) if entries else None
