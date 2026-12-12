from __future__ import annotations

import httpx

from app.connectors.base import Connector, ConnectorError
from app.main import create_app
from app.models import Asset, Kind, Work


class FakeConnector(Connector):
    id = "fake"
    kinds = (Kind.book,)
    description = "fake source for tests"

    def __init__(self, works: list[Work]) -> None:
        super().__init__(None)  # type: ignore[arg-type]
        self.works = works

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        return self.works[:limit]

    async def detail(self, external_id: str) -> Work | None:
        for work in self.works:
            if work.id == f"{self.id}:{external_id}":
                return work
        return None


class BrokenConnector(Connector):
    id = "broken"
    kinds = (Kind.book,)

    def __init__(self) -> None:
        super().__init__(None)  # type: ignore[arg-type]

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        raise ConnectorError("broken: upstream exploded")

    async def detail(self, external_id: str) -> Work | None:
        raise ConnectorError("broken: upstream exploded")


def _works() -> list[Work]:
    return [
        Work(
            id="fake:1",
            source="fake",
            kind=Kind.book,
            title="Frankenstein",
            authors=["Mary Shelley"],
            assets=[Asset(format="epub", url="https://example/epub")],
        ),
        Work(
            id="fake:2",
            source="fake",
            kind=Kind.book,
            title="Dracula",
            authors=["Bram Stoker"],
        ),
    ]


def _app():
    return create_app([FakeConnector(_works())])


async def _call(app, method: str, url: str, **kwargs):  # type: ignore[no-untyped-def]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, url, **kwargs)


async def test_root_and_health() -> None:
    app = _app()
    root = await _call(app, "GET", "/")
    assert root.status_code == 200
    assert root.json()["docs"] == "/docs"
    health = await _call(app, "GET", "/healthz")
    assert health.json() == {"status": "ok", "sources": 1, "cache_entries": 0}


async def test_sources_endpoint() -> None:
    response = await _call(_app(), "GET", "/api/v1/sources")
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "fake",
            "kinds": ["book"],
            "description": "fake source for tests",
            "enabled": True,
        }
    ]


async def test_search_and_headers() -> None:
    response = await _call(_app(), "GET", "/api/v1/search", params={"q": "dune"})
    assert response.status_code == 200
    assert response.headers["X-Request-Id"]
    assert response.headers["X-Response-Time-ms"]
    body = response.json()
    assert body["total"] == 2
    assert [work["title"] for work in body["results"]] == ["Frankenstein", "Dracula"]
    assert body["sources"][0]["ok"] is True


async def test_search_pagination() -> None:
    response = await _call(
        _app(), "GET", "/api/v1/search", params={"q": "dune", "limit": 1, "offset": 1}
    )
    body = response.json()
    assert [work["title"] for work in body["results"]] == ["Dracula"]
    assert body["next_offset"] is None


async def test_search_unknown_source() -> None:
    response = await _call(
        _app(), "GET", "/api/v1/search", params={"q": "dune", "sources": "nope"}
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "unknown_source"
    assert error["hint"].startswith("available sources:")


async def test_search_unknown_kind() -> None:
    response = await _call(
        _app(), "GET", "/api/v1/search", params={"q": "dune", "kinds": "banana"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_kind"


async def test_search_missing_query() -> None:
    response = await _call(_app(), "GET", "/api/v1/search")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


async def test_search_blank_query() -> None:
    response = await _call(_app(), "GET", "/api/v1/search", params={"q": "   "})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


async def test_search_degraded_source() -> None:
    app = create_app([FakeConnector(_works()), BrokenConnector()])
    response = await _call(app, "GET", "/api/v1/search", params={"q": "dune"})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    broken = next(
        source for source in body["sources"] if source["source"] == "broken"
    )
    assert broken["ok"] is False
    assert "upstream exploded" in broken["error"]
    assert body["warnings"]


async def test_detail_found_and_missing() -> None:
    app = _app()
    found = await _call(app, "GET", "/api/v1/works/fake:1")
    assert found.status_code == 200
    assert found.json()["title"] == "Frankenstein"
    missing = await _call(app, "GET", "/api/v1/works/fake:999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


async def test_detail_unknown_source_and_bad_id() -> None:
    app = _app()
    unknown = await _call(app, "GET", "/api/v1/works/nope:1")
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "unknown_source"
    bad = await _call(app, "GET", "/api/v1/works/justanid")
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_work_id"


async def test_detail_upstream_error_is_502() -> None:
    app = create_app([BrokenConnector()])
    response = await _call(app, "GET", "/api/v1/works/broken:1")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


def test_openapi_lists_routes() -> None:
    schema = _app().openapi()
    assert "/api/v1/search" in schema["paths"]
    assert "/api/v1/top" in schema["paths"]
    assert "/api/v1/categories" in schema["paths"]
    assert "/api/v1/sources" in schema["paths"]
    assert "/api/v1/works/{work_id}" in schema["paths"]
    assert "/api/v1/download/{work_id}" in schema["paths"]


async def test_categories_and_top_endpoints() -> None:
    app = _app()
    cats = await _call(app, "GET", "/api/v1/categories")
    assert cats.status_code == 200
    assert any(item["id"] == "fiction" for item in cats.json())

    top = await _call(app, "GET", "/api/v1/top", params={"downloadable": "true"})
    assert top.status_code == 200
    assert [work["title"] for work in top.json()["results"]] == ["Frankenstein"]

    by_cat = await _call(app, "GET", "/api/v1/search", params={"category": "fiction"})
    assert by_cat.status_code == 200
    assert by_cat.json()["query"] == "fiction"


async def test_search_downloadable_and_format_filters() -> None:
    works = [
        Work(
            id="fake:1",
            source="fake",
            kind=Kind.book,
            title="EPUB Book",
            subjects=["Science Fiction"],
            assets=[Asset(format="epub", url="https://example/1.epub")],
        ),
        Work(
            id="fake:2",
            source="fake",
            kind=Kind.book,
            title="HTML Page Only",
            subjects=["Science Fiction"],
            assets=[Asset(format="html", url="https://example/page.html")],
        ),
        Work(
            id="fake:3",
            source="fake",
            kind=Kind.book,
            title="No Assets",
            subjects=["History"],
        ),
    ]
    app = create_app([FakeConnector(works)])
    dl = await _call(
        app, "GET", "/api/v1/search", params={"q": "book", "downloadable": "true"}
    )
    assert [w["id"] for w in dl.json()["results"]] == ["fake:1"]

    by_fmt = await _call(
        app, "GET", "/api/v1/search", params={"q": "book", "format": "epub"}
    )
    assert [w["id"] for w in by_fmt.json()["results"]] == ["fake:1"]

    by_cat = await _call(
        app, "GET", "/api/v1/search", params={"q": "book", "category": "history"}
    )
    assert [w["id"] for w in by_cat.json()["results"]] == ["fake:3"]


async def test_work_assets_expose_download_url() -> None:
    app = _app()
    searched = await _call(app, "GET", "/api/v1/search", params={"q": "frankenstein"})
    assert searched.status_code == 200
    assert (
        searched.json()["results"][0]["assets"][0]["download_url"]
        == "/api/v1/download/fake%3A1?index=0"
    )
    detail = await _call(app, "GET", "/api/v1/works/fake:1")
    assert detail.status_code == 200
    assert (
        detail.json()["assets"][0]["download_url"]
        == "/api/v1/download/fake%3A1?index=0"
    )


async def test_search_rejects_invalid_sort() -> None:
    response = await _call(
        _app(), "GET", "/api/v1/search", params={"q": "dune", "sort": "magic"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


async def test_search_rejects_reversed_year_range() -> None:
    response = await _call(
        _app(),
        "GET",
        "/api/v1/search",
        params={"q": "dune", "year_from": 2020, "year_to": 1990},
    )
    assert response.status_code == 400
    assert "year_from" in response.json()["error"]["message"]


async def test_ui_is_served() -> None:
    response = await _call(_app(), "GET", "/ui/")
    assert response.status_code == 200
    assert "Lumen" in response.text
    assert "app.js" in response.text
    assert "text/html" in response.headers["content-type"]


async def test_download_streams_asset(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"epub-bytes",
            headers={
                "content-type": "application/epub+zip",
                "content-length": "10",
            },
        )

    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("app.main.get_client", lambda: mock)
    try:
        response = await _call(_app(), "GET", "/api/v1/download/fake:1", params={"index": 0})
    finally:
        await mock.aclose()
    assert response.status_code == 200
    assert response.content == b"epub-bytes"
    assert response.headers["content-type"] == "application/epub+zip"
    assert response.headers["content-disposition"] == (
        'attachment; filename="frankenstein.epub"'
    )


async def test_download_forwards_range(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["range"] == "bytes=0-3"
        return httpx.Response(
            206,
            content=b"epub",
            headers={
                "content-type": "application/epub+zip",
                "content-range": "bytes 0-3/10",
                "accept-ranges": "bytes",
            },
        )

    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("app.main.get_client", lambda: mock)
    try:
        response = await _call(
            _app(),
            "GET",
            "/api/v1/download/fake:1",
            headers={"Range": "bytes=0-3"},
        )
    finally:
        await mock.aclose()
    assert response.status_code == 206
    assert response.content == b"epub"
    assert response.headers["content-range"] == "bytes 0-3/10"


async def test_download_rejects_bad_index() -> None:
    response = await _call(
        _app(), "GET", "/api/v1/download/fake:1", params={"index": 9}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "asset_not_found"


async def test_download_requires_assets() -> None:
    app = create_app([FakeConnector([_works()[1]])])
    response = await _call(app, "GET", "/api/v1/download/fake:2")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "asset_not_found"


async def test_download_rejects_private_url() -> None:
    work = Work(
        id="fake:private",
        source="fake",
        kind=Kind.book,
        title="Private",
        assets=[Asset(format="pdf", url="http://127.0.0.1/secret.pdf")],
    )
    app = create_app([FakeConnector([work])])
    response = await _call(app, "GET", "/api/v1/download/fake:private")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsafe_asset_url"


async def test_download_rejects_redirect_to_private_url(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.org":
            return httpx.Response(
                302, headers={"location": "http://127.0.0.1/secret.pdf"}
            )
        return httpx.Response(200, content=b"nope")

    mock = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    monkeypatch.setattr("app.main.get_client", lambda: mock)
    work = Work(
        id="fake:redir",
        source="fake",
        kind=Kind.book,
        title="Redirect",
        assets=[Asset(format="pdf", url="https://example.org/book.pdf")],
    )
    app = create_app([FakeConnector([work])])
    try:
        response = await _call(app, "GET", "/api/v1/download/fake:redir")
    finally:
        await mock.aclose()
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsafe_asset_url"


async def test_download_resolves_interstitials(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/se.epub" and request.url.query == b"download-token=abc":
            return httpx.Response(
                200,
                content=b"PK\x03\x04epub",
                headers={"content-type": "application/epub+zip"},
            )
        if request.url.path == "/se.epub":
            return httpx.Response(
                200,
                text='<meta http-equiv="refresh" content="0; url=/se.epub?download-token=abc"/>',
                headers={"content-type": "application/xhtml+xml; charset=utf-8"},
            )
        if request.url.path == "/get.php" and request.url.query == b"md5=123":
            return httpx.Response(
                200,
                text='<a href="get.php?md5=123&key=xyz">GET</a>',
                headers={"content-type": "text/html; charset=UTF-8"},
            )
        if request.url.path == "/get.php" and request.url.query == b"md5=123&key=xyz":
            return httpx.Response(
                200,
                content=b"PK\x03\x04libgen",
                headers={"content-type": "application/octet-stream"},
            )
        return httpx.Response(404)

    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("app.main.get_client", lambda: mock)
    work = Work(
        id="fake:epubs",
        source="fake",
        kind=Kind.book,
        title="Book Title",
        assets=[
            Asset(format="epub", url="https://example.org/se.epub"),
            Asset(format="epub", url="https://example.org/get.php?md5=123"),
        ],
    )
    app = create_app([FakeConnector([work])])
    try:
        r1 = await _call(app, "GET", "/api/v1/download/fake:epubs", params={"index": 0})
        r2 = await _call(app, "GET", "/api/v1/download/fake:epubs", params={"index": 1})
    finally:
        await mock.aclose()
    assert r1.status_code == 200
    assert r1.content == b"PK\x03\x04epub"
    assert r2.status_code == 200
    assert r2.content == b"PK\x03\x04libgen"
    assert r2.headers["content-disposition"] == 'attachment; filename="book-title.epub"'
