from __future__ import annotations

import pytest

from app.cache import TTLCache
from app.connectors.base import Connector, ConnectorError
from app.models import Asset, Kind, Work
from app.service import SearchService, dedupe, dedupe_key


def _work(
    source: str,
    external: str,
    title: str,
    *,
    kind: Kind = Kind.book,
    authors: list[str] | None = None,
    identifiers: dict[str, str] | None = None,
    assets: list[Asset] | None = None,
) -> Work:
    return Work(
        id=f"{source}:{external}",
        source=source,
        kind=kind,
        title=title,
        authors=authors or [],
        identifiers=identifiers or {},
        assets=assets or [],
    )


class FakeConnector(Connector):
    def __init__(self, source_id: str, works: list[Work]) -> None:
        super().__init__(None)  # type: ignore[arg-type]
        self.id = source_id
        self.works = works
        self.kinds = (Kind.book,)

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        return self.works[:limit]

    async def detail(self, external_id: str) -> Work | None:
        for work in self.works:
            if work.id == f"{self.id}:{external_id}":
                return work
        return None


class FailingConnector(Connector):
    id = "broken"
    kinds = (Kind.book,)

    def __init__(self) -> None:
        super().__init__(None)  # type: ignore[arg-type]
        self.calls = 0

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        self.calls += 1
        raise ConnectorError("broken: upstream exploded")


def test_dedupe_merges_assets_by_isbn() -> None:
    first = _work(
        "gutendex",
        "1",
        "Frankenstein",
        identifiers={"isbn": "978-0-00-000000-0"},
        assets=[Asset(format="epub", url="https://a/epub")],
    )
    second = _work(
        "openlibrary",
        "OL1W",
        "Frankenstein; or, The Modern Prometheus",
        authors=["Mary Shelley"],
        identifiers={"isbn": "9780000000000"},
        assets=[Asset(format="pdf", url="https://a/pdf")],
    )
    merged = dedupe([first, second])
    assert len(merged) == 1
    assert {asset.format for asset in merged[0].assets} == {"epub", "pdf"}
    assert merged[0].authors == ["Mary Shelley"]


def test_dedupe_key_falls_back_to_title_author() -> None:
    one = _work("a", "1", "Dune", authors=["Frank Herbert"])
    two = _work("b", "2", "Dune!", authors=["Frank Herbert"])
    assert dedupe_key(one) == dedupe_key(two)


async def test_federated_search_interleaves_and_degrades() -> None:
    a = FakeConnector(
        "alpha",
        [_work("alpha", str(i), f"Alpha {i}", authors=["A"]) for i in range(3)],
    )
    b = FakeConnector(
        "beta",
        [_work("beta", str(i), f"Beta {i}", authors=["B"]) for i in range(3)],
    )
    service = SearchService([a, b, FailingConnector()], TTLCache())
    response = await service.search("query", limit=4, offset=0, sort="interleave")
    assert [work.source for work in response.results] == ["alpha", "beta", "alpha", "beta"]
    assert response.total == 6
    failed = [status for status in response.sources if not status.ok]
    assert len(failed) == 1 and failed[0].source == "broken"
    assert response.warnings


async def test_federated_search_kinds_filter() -> None:
    books = FakeConnector("books", [_work("books", "1", "A book")])
    papers = FakeConnector("papers", [_work("papers", "1", "A paper", kind=Kind.paper)])
    papers.kinds = (Kind.paper,)
    service = SearchService([books, papers], TTLCache())
    response = await service.search("query", limit=10, offset=0, kinds=[Kind.paper])
    assert [work.source for work in response.results] == ["papers"]
    assert [status.source for status in response.sources] == ["papers"]


async def test_search_unknown_source_selects_none() -> None:
    service = SearchService([FakeConnector("alpha", [])], TTLCache())
    response = await service.search(
        "query", limit=10, offset=0, source_ids=["nope"]
    )
    assert response.results == []
    assert response.warnings


async def test_failure_is_negatively_cached() -> None:
    broken = FailingConnector()
    service = SearchService([broken], TTLCache())
    first = await service.search("query", limit=10, offset=0)
    second = await service.search("query", limit=10, offset=0)
    assert broken.calls == 1
    assert first.sources[0].ok is False
    assert second.sources[0].ok is False
    assert second.sources[0].cached is True


async def test_cached_works_are_not_mutated_by_merging() -> None:
    first = FakeConnector(
        "alpha",
        [
            _work(
                "alpha",
                "1",
                "Dune",
                identifiers={"isbn": "123"},
                assets=[Asset(format="epub", url="https://a/epub")],
            )
        ],
    )
    second = FakeConnector(
        "beta",
        [
            _work(
                "beta",
                "1",
                "Dune",
                identifiers={"isbn": "123"},
                assets=[Asset(format="pdf", url="https://b/pdf")],
            )
        ],
    )
    service = SearchService([first, second], TTLCache())
    one = await service.search("dune", limit=10, offset=0)
    two = await service.search("dune", limit=10, offset=0)
    assert len(one.results[0].assets) == 2
    assert len(two.results[0].assets) == 2
    assert [asset.download_url for asset in one.results[0].assets] == [
        "/api/v1/download/alpha%3A1?index=0",
        "/api/v1/download/beta%3A1?index=0",
    ]
    assert len(first.works[0].assets) == 1
    assert len(second.works[0].assets) == 1


async def test_detail_and_cache() -> None:
    connector = FakeConnector("alpha", [_work("alpha", "1", "One")])
    service = SearchService([connector], TTLCache())
    assert (await service.detail("alpha:1")).title == "One"  # type: ignore[union-attr]
    assert await service.detail("alpha:missing") is None
    with pytest.raises(KeyError):
        await service.detail("unknown:1")
    with pytest.raises(ValueError):
        await service.detail("bad-id")


def test_work_models_exclude_raw() -> None:
    work = _work("a", "1", "T", identifiers={}, assets=[])
    work.raw = {"secret": True}
    assert "raw" not in work.model_dump()


def test_dedupe_merges_same_title_and_author_without_shared_id() -> None:
    with_isbn = _work(
        "openlibrary",
        "1",
        "Dune",
        authors=["Frank Herbert"],
        identifiers={"isbn": "9780441013593"},
    )
    without_isbn = _work("internetarchive", "2", "Dune", authors=["Frank Herbert"])
    merged = dedupe([with_isbn, without_isbn])
    assert len(merged) == 1
    assert merged[0].identifiers["isbn"] == "9780441013593"


async def test_relevance_sort_orders_title_match_first() -> None:
    connector = FakeConnector(
        "alpha",
        [
            _work("alpha", "1", "Unrelated Book"),
            _work("alpha", "2", "Alpha Programming"),
        ],
    )
    service = SearchService([connector], TTLCache())
    default = await service.search("alpha", limit=10, offset=0, sort="interleave")
    ranked = await service.search("alpha", limit=10, offset=0, sort="relevance")
    assert [work.title for work in default.results] == [
        "Unrelated Book",
        "Alpha Programming",
    ]
    assert [work.title for work in ranked.results] == [
        "Alpha Programming",
        "Unrelated Book",
    ]
    assert ranked.results[0].score > ranked.results[1].score


async def test_year_and_language_filters() -> None:
    connector = FakeConnector(
        "alpha",
        [
            _work("alpha", "1", "Old English"),
            _work("alpha", "2", "New English"),
            _work("alpha", "3", "New French"),
        ],
    )
    connector.works[0].year = 1990
    connector.works[0].language = "eng"
    connector.works[1].year = 2020
    connector.works[1].language = "eng"
    connector.works[2].year = 2020
    connector.works[2].language = "fre"
    service = SearchService([connector], TTLCache())
    recent = await service.search("book", limit=10, offset=0, year_from=2010)
    assert {work.title for work in recent.results} == {"New English", "New French"}
    french = await service.search("book", limit=10, offset=0, language="fr")
    assert [work.title for work in french.results] == ["New French"]


def test_identifier_queries_score_exact_match_first() -> None:
    from app.service import relevance_score

    doi_work = _work(
        "crossref",
        "x",
        "Something Else",
        identifiers={"doi": "10.1038/nature12373"},
    )
    isbn_work = _work(
        "openlibrary",
        "y",
        "Good to Great",
        identifiers={"isbn": "9780066620992"},
    )
    arxiv_work = _work(
        "arxiv",
        "z",
        "Attention Is All You Need",
        identifiers={"arxiv": "2401.00001v1"},
    )
    assert relevance_score(doi_work, "https://doi.org/10.1038/nature12373") == 1.0
    assert relevance_score(isbn_work, "ISBN 978-0-06-662099-2") == 1.0
    assert relevance_score(arxiv_work, "2401.00001") == 1.0
    assert relevance_score(doi_work, "10.1038/other.123") < 1.0


async def test_top_enriches_openlibrary_downloads_from_libgen() -> None:
    ol = FakeConnector(
        "openlibrary",
        [_work("openlibrary", "OL1W", "Atomic Habits", authors=["James Clear"])],
    )
    lg = FakeConnector(
        "libgen",
        [
            _work(
                "libgen",
                "99",
                "Atomic Habits: An Easy & Proven Way",
                authors=["James Clear"],
                assets=[Asset(format="epub", url="https://libgen.li/get.php?md5=123")],
            )
        ],
    )
    lg.works = []
    # Return empty from top() so openlibrary work starts without assets,
    # then search() returns the matching LibGen EPUB during enrichment.
    async def top_empty(*, limit: int, offset: int, category: str | None = None):
        return []

    async def search_hit(query: str, *, limit: int, offset: int):
        return [
            _work(
                "libgen",
                "99",
                "Atomic Habits: An Easy & Proven Way",
                authors=["James Clear"],
                assets=[Asset(format="epub", url="https://libgen.li/get.php?md5=123")],
            )
        ]

    lg.top = top_empty  # type: ignore[method-assign]
    lg.search = search_hit  # type: ignore[method-assign]
    ol.top = lambda *, limit, offset, category=None: ol.search("", limit=limit, offset=offset)  # type: ignore[method-assign]

    service = SearchService([ol, lg], TTLCache())
    res = await service.top(limit=5, offset=0, category="self-help", downloadable=True)
    assert len(res.results) == 1
    assert res.results[0].title == "Atomic Habits"
    assert res.results[0].assets[0].format == "epub"
    assert res.results[0].assets[0].download_url == "/api/v1/download/libgen%3A99?index=0"
