from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from app.connectors.arxiv import ArxivConnector
from app.connectors.crossref import CrossrefConnector
from app.connectors.doaj import DoajConnector
from app.connectors.googlebooks import GoogleBooksConnector
from app.connectors.gutendex import GutendexConnector
from app.connectors.internetarchive import InternetArchiveConnector
from app.connectors.libgen import LibGenConnector
from app.connectors.librivox import LibriVoxConnector
from app.connectors.mangadex import MangaDexConnector
from app.connectors.openalex import OpenAlexConnector
from app.connectors.openlibrary import OpenLibraryConnector
from app.connectors.planetebooks import PlanetEbooksConnector
from app.connectors.standardebooks import StandardEbooksConnector
from app.connectors.wikisource import WikisourceConnector
from app.models import Kind

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_gutendex_parses_formats_and_cover() -> None:
    payload = {
        "results": [
            {
                "id": 84,
                "title": "Frankenstein",
                "authors": [{"name": "Shelley, Mary"}],
                "languages": ["en"],
                "subjects": ["Gothic fiction"],
                "formats": {
                    "application/epub+zip": "https://gutenberg/epub",
                    "text/plain; charset=utf-8": "https://gutenberg/txt",
                    "image/jpeg": "https://gutenberg/cover.jpg",
                },
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = GutendexConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    assert len(works) == 1
    work = works[0]
    assert work.id == "gutendex:84"
    assert work.cover == "https://gutenberg/cover.jpg"
    assert {asset.format for asset in work.assets} == {"epub", "txt"}
    assert work.identifiers["gutenberg"] == "84"


async def test_openlibrary_parses_docs() -> None:
    payload = {
        "docs": [
            {
                "key": "/works/OL1W",
                "title": "Frankenstein",
                "author_name": ["Mary Shelley"],
                "first_publish_year": 1818,
                "language": ["eng"],
                "cover_i": 123,
                "isbn": ["9780000000000"],
                "ia": ["frankenstein00shel"],
                "subject": ["Fiction"],
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = OpenLibraryConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    work = works[0]
    assert work.id == "openlibrary:works/OL1W"
    assert work.year == 1818
    assert work.cover == "https://covers.openlibrary.org/b/id/123-L.jpg"
    assert work.identifiers["archive"] == "frankenstein00shel"
    assert work.assets == []


async def test_openalex_reconstructs_abstract_and_pdf() -> None:
    payload = {
        "results": [
            {
                "id": "https://openalex.org/W1",
                "display_name": "A paper",
                "publication_year": 2020,
                "doi": "https://doi.org/10.1/abc",
                "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
                "topics": [{"display_name": "Computing"}],
                "best_oa_location": {"pdf_url": "https://oa/pdf"},
                "abstract_inverted_index": {"hello": [0], "world": [1]},
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = OpenAlexConnector(client)
        works = await connector.search("paper", limit=5, offset=0)
    work = works[0]
    assert work.id == "openalex:W1"
    assert work.description == "hello world"
    assert work.assets[0].url == "https://oa/pdf"
    assert work.identifiers["doi"] == "10.1/abc"


_ARXIV = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.00001v1</id>
    <title>Attention Is All You Need</title>
    <summary>A paper.</summary>
    <published>2017-06-12T00:00:00Z</published>
    <author><name>Ashish Vaswani</name></author>
    <category term="cs.CL"/>
    <link title="pdf" href="https://arxiv.org/pdf/2401.00001" type="application/pdf"/>
    <link rel="alternate" href="https://arxiv.org/abs/2401.00001"/>
  </entry>
</feed>"""


async def test_arxiv_parses_atom() -> None:
    async with _client(lambda request: httpx.Response(200, text=_ARXIV)) as client:
        connector = ArxivConnector(client)
        works = await connector.search("attention", limit=5, offset=0)
    work = works[0]
    assert work.title == "Attention Is All You Need"
    assert work.authors == ["Ashish Vaswani"]
    assert work.year == 2017
    assert work.assets[0].format == "pdf"
    assert work.assets[0].url == "https://arxiv.org/pdf/2401.00001"


async def test_mangadex_cover_and_authors() -> None:
    payload = {
        "data": [
            {
                "id": "manga-1",
                "attributes": {
                    "title": {"en": "Frankenstein"},
                    "description": {"en": "A monster."},
                    "year": 2018,
                    "originalLanguage": "ja",
                    "tags": [{"attributes": {"name": {"en": "Horror"}}}],
                },
                "relationships": [
                    {"type": "cover_art", "attributes": {"fileName": "cover.png"}},
                    {"type": "author", "attributes": {"name": "Creator"}},
                ],
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = MangaDexConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    work = works[0]
    assert work.cover == "https://uploads.mangadex.org/covers/manga-1/cover.png.512.jpg"
    assert work.authors == ["Creator"]
    assert work.subjects == ["Horror"]


_LIBRIVOX_RESULTS = """
<li class="catalog-result">
  <a class="book-cover" href="https://librivox.org/frankenstein-by-mary-shelley/">
    <img src="https://archive.org/download/thumbs/frankenstein.jpg"/>
  </a>
  <div class="result-data">
    <h3><a href="https://librivox.org/frankenstein-by-mary-shelley/">Frankenstein</a></h3>
    <p class="book-author"><a href="/author/1">Mary Shelley <span class="dod-dob">(1797 - 1851)</span></a></p>
    <p class="book-meta">Complete | Solo | English</p>
  </div>
  <div class="download-btn">
    <a href="https://archive.org/compress/frankenstein/formats=64KBPS%20MP3">Download</a>
  </div>
</li>
"""

_LIBRIVOX_PAGE = """
<html><body>
<h1>Menu</h1>
<h1>Frankenstein</h1>
<p class="book-page-author"><a href="/author/1">Mary Shelley <span>(1797 - 1851)</span></a></p>
<p class="description">An audiobook.</p>
<img src="https://archive.org/download/frankenstein/cover.jpg"/>
<a href="https://archive.org/compress/frankenstein/formats=64KBPS%20MP3">Download</a>
<a href="https://archive.org/compress/frankenstein.zip">zip</a>
</body></html>
"""


async def test_librivox_parses_audiobook() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/advanced_search":
            return httpx.Response(
                200, json={"status": "SUCCESS", "results": _LIBRIVOX_RESULTS}
            )
        if request.url.path == "/frankenstein-by-mary-shelley/":
            return httpx.Response(200, text=_LIBRIVOX_PAGE)
        return httpx.Response(404)

    async with _client(handler) as client:
        connector = LibriVoxConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
        detail = await connector.detail("frankenstein-by-mary-shelley")
    work = works[0]
    assert work.id == "librivox:frankenstein-by-mary-shelley"
    assert work.authors == ["Mary Shelley"]
    assert work.language == "English"
    assert work.assets[0].format == "mp3"
    assert work.cover == "https://archive.org/download/thumbs/frankenstein.jpg"
    assert detail is not None
    assert detail.title == "Frankenstein"
    assert detail.description == "An audiobook."
    assert detail.cover == "https://archive.org/download/frankenstein/cover.jpg"
    assert detail.assets[0].url == "https://archive.org/compress/frankenstein.zip"


async def test_internetarchive_parses_docs() -> None:
    payload = {
        "response": {
            "docs": [
                {
                    "identifier": "frankenstein00shel",
                    "title": "Frankenstein",
                    "creator": "Mary Shelley",
                    "year": "1818",
                    "mediatype": "texts",
                    "language": ["eng", "fre"],
                    "subject": ["Fiction"],
                }
            ]
        }
    }

    async with _client(
        lambda request: httpx.Response(200, json=payload)
    ) as client:
        connector = InternetArchiveConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    work = works[0]
    assert work.id == "internetarchive:frankenstein00shel"
    assert work.cover == "https://archive.org/services/img/frankenstein00shel"
    assert work.year == 1818
    assert work.language == "eng"


async def test_internetarchive_ranks_title_matches() -> None:
    payload = {
        "response": {
            "docs": [
                {
                    "identifier": "relentless",
                    "title": "Relentless From Good To Great To Unstoppable",
                    "creator": "Tim Grover",
                    "mediatype": "texts",
                },
                {
                    "identifier": "goodtogreatwhyso0000coll",
                    "title": "Good to great : why some companies make the leap",
                    "creator": "Collins, James C.",
                    "mediatype": "texts",
                    "publisher": ["HarperBusiness"],
                    "isbn": ["9780066620992"],
                },
            ]
        }
    }
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=payload)

    async with _client(handler) as client:
        connector = InternetArchiveConnector(client)
        works = await connector.search("good to great", limit=1, offset=0)
    assert works[0].id == "internetarchive:goodtogreatwhyso0000coll"
    assert works[0].publisher == "HarperBusiness"
    assert works[0].isbn == ["9780066620992"]
    assert 'title:("good to great")' in seen["q"]


async def test_internetarchive_detail_exposes_public_files() -> None:
    payload = {
        "metadata": {
            "identifier": "gtg",
            "title": "Good to Great",
            "creator": "Jim Collins",
            "mediatype": "texts",
        },
        "files": [
            {"name": "gtg.epub", "format": "EPUB", "size": "100"},
            {"name": "gtg.pdf", "format": "Text PDF", "size": "200", "private": "true"},
            {"name": "gtg_encrypted.pdf", "format": "ACS Encrypted PDF"},
        ],
    }

    async with _client(
        lambda request: httpx.Response(200, json=payload)
    ) as client:
        connector = InternetArchiveConnector(client)
        work = await connector.detail("gtg")
    assert work is not None
    assert [asset.format for asset in work.assets] == ["epub"]
    assert work.assets[0].url == "https://archive.org/download/gtg/gtg.epub"
    assert work.assets[0].size == 100


async def test_googlebooks_parses_volume() -> None:
    payload = {
        "items": [
            {
                "id": "vol1",
                "volumeInfo": {
                    "title": "Frankenstein",
                    "authors": ["Mary Shelley"],
                    "publishedDate": "1818-01-01",
                    "language": "en",
                    "description": "A novel.",
                    "categories": ["Fiction"],
                    "imageLinks": {"thumbnail": "http://books/cover.jpg"},
                    "industryIdentifiers": [
                        {"type": "ISBN_13", "identifier": "9780000000000"}
                    ],
                    "infoLink": "https://books.google/vol1",
                },
                "accessInfo": {"publicDomain": True},
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = GoogleBooksConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    work = works[0]
    assert work.cover == "https://books/cover.jpg"
    assert work.identifiers["isbn"] == "9780000000000"
    assert work.license == "public-domain"


_OPDS = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>Frankenstein</title>
    <author><name>Mary Shelley</name></author>
    <id>https://standardebooks.org/ebooks/mary-shelley/frankenstein</id>
    <summary>A novel.</summary>
    <link rel="http://opds-spec.org/image" type="image/jpeg" href="https://standardebooks.org/cover.jpg"/>
    <link rel="http://opds-spec.org/acquisition" type="application/epub+zip" href="https://standardebooks.org/frankenstein.epub"/>
    <link rel="http://opds-spec.org/acquisition" type="application/x-mobipocket-ebook" href="https://standardebooks.org/frankenstein.azw3"/>
  </entry>
</feed>"""


async def test_standardebooks_feed_cache_and_filter() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text=_OPDS)

    async with _client(handler) as client:
        connector = StandardEbooksConnector(client)
        hits = await connector.search("frankenstein", limit=5, offset=0)
        misses = await connector.search("dracula", limit=5, offset=0)
    assert len(hits) == 1
    assert hits[0].cover == "https://standardebooks.org/cover.jpg"
    assert {asset.format for asset in hits[0].assets} == {"epub", "azw3"}
    assert misses == []
    assert calls == 1


_PLANET_SEARCH = """
<!doctype html><html><body>
 <h2 class="fusion-post-title"><a href="/frankenstein/">Frankenstein</a></h2>
 <h2 class="fusion-post-title"><a href="/dracula/">Dracula</a></h2>
</body></html>
"""
_PLANET_DETAIL = """
<!doctype html><html><head>
 <meta property="og:image" content="/covers/frankenstein.png">
</head><body>
 <h1 class="entry-title">Frankenstein</h1>
 <a href="/downloads/frankenstein.epub">EPUB</a>
 <a href="/downloads/frankenstein.pdf">PDF</a>
</body></html>
"""


async def test_planetebooks_search_and_detail() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text=_PLANET_SEARCH)
        if request.url.path == "/frankenstein/":
            return httpx.Response(200, text=_PLANET_DETAIL)
        return httpx.Response(404)

    async with _client(handler) as client:
        connector = PlanetEbooksConnector(client)
        works = await connector.search("frankenstein", limit=10, offset=0)
        detail = await connector.detail("https://www.planetebook.com/frankenstein/")
    assert [work.title for work in works] == ["Frankenstein"]
    assert detail is not None
    assert detail.cover == "https://www.planetebook.com/covers/frankenstein.png"
    assert {asset.format for asset in detail.assets} == {"epub", "pdf"}


_LIBGEN = """
<html><body><table id="tablelibgen">
<thead><tr>
 <th>Title</th><th>Author(s)</th><th>Year</th><th>Language</th>
 <th>Size</th><th>Extension</th>
</tr></thead>
<tbody>
<tr>
 <td><a href="/edition.php?id=1">Frankenstein</a></td>
 <td>Mary Shelley</td><td>1818</td><td>English</td><td>1 MB</td><td>epub</td>
 <td><a href="/ads.php?md5=abc123">mirror</a></td>
</tr>
</tbody></table></body></html>
"""


async def test_libgen_parses_table() -> None:
    async with _client(lambda request: httpx.Response(200, text=_LIBGEN)) as client:
        connector = LibGenConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    work = works[0]
    assert work.title == "Frankenstein"
    assert work.source_url == "https://libgen.li/edition.php?id=1"
    assert work.assets[0].url == "https://libgen.li/get.php?md5=abc123"
    assert work.assets[0].size == 1024 * 1024
    assert work.assets[0].checksum == "abc123"


_LIBGEN_RANKED = """
<html><body><table id="tablelibgen">
<thead><tr>
 <th>ID Time Title Series</th><th>Author(s)</th><th>Publisher</th>
 <th>Year</th><th>Language</th><th>Pages</th><th>Size</th><th>Ext.</th>
 <th>Mirrors</th>
</tr></thead><tbody>
<tr>
 <td><b>Good to Great 6</b><br/>
  <a href="/edition.php?id=1">Good to Great (Book 6) Turning the Flywheel</a>
 </td>
 <td>Jim Collins</td><td>HarperBusiness</td><td>2019</td><td>English</td>
 <td>0</td><td>915 kB</td><td>epub</td>
 <td><a href="/ads.php?md5=aaa">1</a></td>
</tr>
<tr>
 <td><b>Good to Great 1</b><br/>
  <a href="/edition.php?id=2">Good to Great</a><br/>
  <a href="/edition.php?id=2">0062119206; 9780062119209</a>
 </td>
 <td>Collins, Jim</td><td>Harper Collins</td><td>2011</td><td>English</td>
 <td>0 / 46</td><td>7 MB</td><td>epub</td>
 <td><a href="/ads.php?md5=bbb">1</a></td>
</tr>
</tbody></table></body></html>
"""


async def test_libgen_ranks_exact_title_and_parses_metadata() -> None:
    async with _client(
        lambda request: httpx.Response(200, text=_LIBGEN_RANKED)
    ) as client:
        connector = LibGenConnector(client)
        works = await connector.search("good to great", limit=1, offset=0)
    work = works[0]
    assert work.title == "Good to Great"
    assert work.series == "Good to Great 1"
    assert work.publisher == "Harper Collins"
    assert work.pages == 46
    assert work.isbn == ["0062119206", "9780062119209"]
    assert work.assets[0].format == "epub"
    assert work.assets[0].size == 7 * 1024**2


_LIBGEN_DETAIL = """
<html><body>
<img src="/covers/7445000/abc.jpg"/>
<p><strong>Series:</strong> Good to Great 1</p>
<p><strong>Title:</strong> Good to Great</p>
<p><strong>Author(s):</strong> Collins, Jim</p>
<p><strong>Publisher:</strong> Harper Collins</p>
<p><strong>Year:</strong> 2011</p>
<p><strong>ISBN:</strong> <a href="#">9780062119209</a>; <a href="#">0062119206</a></p>
<p><label><strong>Language:</strong></label> English</p>
<p><label><strong>Tags:</strong></label> <a href="#">Business</a>; <a href="#">Management</a></p>
<p><font><strong><p>Edition ID:</p></strong> 206985177</font></p>
<a href="json.php?object=e&amp;addkeys=*&amp;ids=206985177">JSON</a>
<a href="ads.php?md5=06d7db1bf9e36555d3aa11c40e6326e5">mirror</a>
<p>Size: 7 MB (7766118 B) Extension: epub</p>
</body></html>
"""


async def test_libgen_detail_parses_metadata_and_file() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/edition.php":
            return httpx.Response(200, text=_LIBGEN_DETAIL)
        if request.url.path == "/json.php":
            return httpx.Response(
                200,
                json={
                    "206985177": {
                        "add": {
                            "1": {
                                "name_en": "Description",
                                "value": "<p>The Challenge</p>",
                            }
                        }
                    }
                },
            )
        return httpx.Response(404)

    async with _client(handler) as client:
        connector = LibGenConnector(client)
        work = await connector.detail("206985177")
    assert work is not None
    assert work.id == "libgen:206985177"
    assert work.title == "Good to Great"
    assert work.authors == ["Collins, Jim"]
    assert work.publisher == "Harper Collins"
    assert work.language == "English"
    assert work.isbn == ["9780062119209", "0062119206"]
    assert work.subjects == ["Business", "Management"]
    assert work.description == "The Challenge"
    assert work.assets[0].format == "epub"
    assert work.assets[0].size == 7766118
    assert work.assets[0].checksum == "06d7db1bf9e36555d3aa11c40e6326e5"


async def test_libgen_without_table_raises() -> None:
    from app.connectors.base import ConnectorError

    async with _client(
        lambda request: httpx.Response(200, text="<html></html>")
    ) as client:
        connector = LibGenConnector(client)
        with pytest.raises(ConnectorError):
            await connector.search("x", limit=5, offset=0)


async def test_crossref_parses_work() -> None:
    payload = {
        "message": {
            "items": [
                {
                    "DOI": "10.1/abc",
                    "title": ["A Paper"],
                    "author": [{"given": "Ada", "family": "Lovelace"}],
                    "issued": {"date-parts": [[2020, 1, 1]]},
                    "type": "journal-article",
                    "publisher": "ACM",
                    "container-title": ["Journal of Tests"],
                    "abstract": "<jats:p>Hello &amp; world</jats:p>",
                    "subject": ["Computing"],
                    "ISBN": ["9780000000000"],
                    "URL": "https://doi.org/10.1/abc",
                    "link": [
                        {
                            "URL": "https://oa/paper.pdf",
                            "content-type": "application/pdf",
                        }
                    ],
                    "license": [
                        {"URL": "https://creativecommons.org/licenses/by/4.0/"}
                    ],
                }
            ]
        }
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = CrossrefConnector(client)
        works = await connector.search("paper", limit=5, offset=0)
    work = works[0]
    assert work.id == "crossref:10.1/abc"
    assert work.kind is Kind.paper
    assert work.authors == ["Ada Lovelace"]
    assert work.year == 2020
    assert work.series == "Journal of Tests"
    assert work.description == "Hello & world"
    assert work.identifiers["isbn"] == "9780000000000"
    assert [asset.format for asset in work.assets] == ["pdf"]


async def test_crossref_book_type_maps_to_book() -> None:
    payload = {
        "message": {
            "items": [
                {
                    "DOI": "10.1/book",
                    "title": ["A Book"],
                    "type": "edited-book",
                }
            ]
        }
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = CrossrefConnector(client)
        works = await connector.search("book", limit=5, offset=0)
    assert works[0].kind is Kind.book
    assert works[0].assets == []
    assert works[0].source_url == "https://doi.org/10.1/book"


async def test_doaj_parses_article() -> None:
    payload = {
        "results": [
            {
                "id": "abc123",
                "bibjson": {
                    "title": "Dune",
                    "author": [{"name": "Frank Herbert"}],
                    "year": "1965",
                    "abstract": "A novel.",
                    "journal": {
                        "title": "Journal of Tests",
                        "publisher": "Test Press",
                        "language": ["EN"],
                    },
                    "identifier": [
                        {"type": "doi", "id": "10.1/dune"},
                        {"type": "eissn", "id": "1234-5678"},
                    ],
                    "link": [
                        {"type": "fulltext", "url": "https://oa/dune.pdf"}
                    ],
                    "subject": [{"term": "Science"}],
                    "keywords": ["desert"],
                },
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = DoajConnector(client)
        works = await connector.search("dune", limit=5, offset=0)
    work = works[0]
    assert work.id == "doaj:abc123"
    assert work.kind is Kind.paper
    assert work.authors == ["Frank Herbert"]
    assert work.year == 1965
    assert work.series == "Journal of Tests"
    assert work.identifiers["doi"] == "10.1/dune"
    assert work.identifiers["issn"] == "1234-5678"
    assert work.assets[0].format == "pdf"
    assert work.subjects == ["Science", "desert"]


async def test_wikisource_orders_by_search_rank() -> None:
    payload = {
        "query": {
            "pages": [
                {
                    "pageid": 2,
                    "index": 2,
                    "title": "Second",
                    "extract": "second text",
                    "fullurl": "https://wikisource/Second",
                },
                {
                    "pageid": 1,
                    "index": 1,
                    "title": "First",
                    "extract": "first text",
                    "pagelanguage": "en",
                    "thumbnail": {"source": "https://wikisource/first.jpg"},
                    "fullurl": "https://wikisource/First",
                },
            ]
        }
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = WikisourceConnector(client)
        works = await connector.search("text", limit=5, offset=0)
    assert [work.title for work in works] == ["First", "Second"]
    assert works[0].id == "wikisource:1"
    assert works[0].cover == "https://wikisource/first.jpg"
    assert works[0].assets[0].format == "html"
    assert works[0].description == "first text"


_OTL = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>https://open.umn.edu/opentextbooks/textbooks/college-physics</id>
    <title>College Physics</title>
    <link rel="alternate" type="text/html" href="https://open.umn.edu/opentextbooks/textbooks/college-physics"/>
    <author><name>Open Textbook Library</name></author>
    <content type="html">&lt;img src="https://cover.jpg"/&gt;A physics book.</content>
  </entry>
</feed>"""

_OTL_PAGE = """
<!doctype html><html><head>
 <meta property="og:image" content="https://cover-detail.jpg">
 <meta name="description" content="A detailed physics book.">
</head><body><h1>College Physics</h1></body></html>
"""


async def test_opentextbooks_search_and_detail() -> None:
    from app.connectors.opentextbooks import OpenTextbooksConnector

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/opentextbooks/textbooks":
            return httpx.Response(200, text=_OTL)
        if request.url.path == "/opentextbooks/textbooks/college-physics":
            return httpx.Response(200, text=_OTL_PAGE)
        return httpx.Response(404)

    async with _client(handler) as client:
        connector = OpenTextbooksConnector(client)
        works = await connector.search("physics", limit=5, offset=0)
        detail = await connector.detail("college-physics")
    work = works[0]
    assert work.id == "opentextbooks:college-physics"
    assert work.title == "College Physics"
    assert work.authors == []
    assert work.publisher == "Open Textbook Library"
    assert work.cover == "https://cover.jpg"
    assert work.description == "A physics book."
    assert work.assets == []
    assert work.source_url == "https://open.umn.edu/opentextbooks/textbooks/college-physics"
    assert detail is not None
    assert detail.cover == "https://cover-detail.jpg"
    assert detail.description == "A detailed physics book."


async def test_openlibrary_isbn_uses_isbn_filter() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "docs": [
                    {
                        "key": "/works/OL1W",
                        "title": "Good to Great",
                        "isbn": ["9780066620992"],
                    }
                ]
            },
        )

    async with _client(handler) as client:
        connector = OpenLibraryConnector(client)
        works = await connector.search("ISBN 978-0-06-662099-2", limit=5, offset=0)
    assert works[0].title == "Good to Great"
    assert seen["isbn"] == "9780066620992"
    assert "q" not in seen


async def test_crossref_doi_lookup_hits_work_endpoint() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(
            200,
            json={
                "message": {
                    "DOI": "10.1038/nature12373",
                    "title": ["A DOI paper"],
                    "type": "journal-article",
                }
            },
        )

    async with _client(handler) as client:
        connector = CrossrefConnector(client)
        works = await connector.search(
            "https://doi.org/10.1038/nature12373", limit=5, offset=0
        )
    assert works[0].identifiers["doi"] == "10.1038/nature12373"
    assert seen["path"] == "/works/10.1038/nature12373"


async def test_openalex_doi_lookup_hits_doi_endpoint() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(
            200,
            json={
                "id": "https://openalex.org/W1",
                "display_name": "A DOI paper",
                "doi": "https://doi.org/10.1038/nature12373",
            },
        )

    async with _client(handler) as client:
        connector = OpenAlexConnector(client)
        works = await connector.search("10.1038/nature12373", limit=5, offset=0)
    assert works[0].title == "A DOI paper"
    assert seen["path"] == "/works/doi:10.1038/nature12373"


async def test_arxiv_id_lookup_uses_id_list() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, text=_ARXIV)

    async with _client(handler) as client:
        connector = ArxivConnector(client)
        works = await connector.search("arXiv:2401.00001v1", limit=5, offset=0)
    assert works[0].title == "Attention Is All You Need"
    assert seen["id_list"] == "2401.00001v1"
    assert "search_query" not in seen


async def test_gutendex_numeric_id_lookup() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={"results": [{"id": 84, "title": "Frankenstein", "formats": {}}]},
        )

    async with _client(handler) as client:
        connector = GutendexConnector(client)
        works = await connector.search("84", limit=5, offset=0)
    assert works[0].id == "gutendex:84"
    assert seen["ids"] == "84"
    assert "search" not in seen


async def test_gutendex_falls_back_to_gutenberg_opds() -> None:
    opds = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>https://www.gutenberg.org/ebooks/authors/search.opds/?query=frankenstein</id>
        <title>Authors</title>
      </entry>
      <entry>
        <id>https://www.gutenberg.org/ebooks/84.opds</id>
        <title>Frankenstein; or, The modern Prometheus</title>
        <content type="text">Mary Wollstonecraft Shelley</content>
      </entry>
    </feed>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gutendex.com":
            return httpx.Response(403)
        return httpx.Response(200, text=opds)

    async with _client(handler) as client:
        connector = GutendexConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
    assert len(works) == 1
    assert works[0].id == "gutendex:84"
    assert works[0].authors == ["Mary Wollstonecraft Shelley"]
    assert works[0].assets[0].format == "epub"
    assert works[0].assets[0].url == "https://www.gutenberg.org/ebooks/84.epub3.images"


async def test_standardebooks_falls_back_to_web_search_and_detail() -> None:
    list_html = """
    <ol>
      <li typeof="schema:Book" about="/ebooks/mary-shelley/frankenstein">
        <img property="schema:image" src="/images/covers/frankenstein.jpg"/>
        <p><a property="schema:url" href="/ebooks/mary-shelley/frankenstein">
          <span property="schema:name">Frankenstein</span>
        </a></p>
        <p><a property="schema:author" href="/ebooks/mary-shelley">
          <span property="schema:name">Mary Shelley</span>
        </a></p>
      </li>
    </ol>"""
    detail_html = """
    <html><head>
      <meta property="og:image" content="/images/covers/frankenstein-lg.jpg"/>
      <meta name="description" content="Gothic classic."/>
    </head><body>
      <h1>Frankenstein</h1>
      <a href="/ebooks/mary-shelley/frankenstein/downloads/mary-shelley_frankenstein.epub">epub</a>
      <a href="/ebooks/mary-shelley/frankenstein/downloads/mary-shelley_frankenstein.azw3">azw3</a>
    </body></html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/feeds/opds":
            return httpx.Response(401)
        if request.url.path == "/ebooks":
            return httpx.Response(200, text=list_html)
        if request.url.path == "/ebooks/mary-shelley/frankenstein":
            return httpx.Response(200, text=detail_html)
        return httpx.Response(404)

    async with _client(handler) as client:
        connector = StandardEbooksConnector(client)
        works = await connector.search("frankenstein", limit=5, offset=0)
        detail = await connector.detail("mary-shelley/frankenstein")
    assert len(works) == 1
    assert works[0].id == "standardebooks:mary-shelley/frankenstein"
    assert works[0].authors == ["Mary Shelley"]
    assert works[0].assets[0].format == "epub"
    assert detail is not None
    assert [asset.format for asset in detail.assets] == ["epub", "azw3"]


async def test_internetarchive_search_enriches_public_epubs() -> None:
    search_payload = {
        "response": {
            "docs": [
                {
                    "identifier": "lending_copy",
                    "title": "Dune",
                    "mediatype": "texts",
                    "access-restricted-item": "true",
                    "format": ["ACS Encrypted PDF"],
                },
                {
                    "identifier": "public_dune",
                    "title": "Dune",
                    "mediatype": "texts",
                    "format": ["EPUB", "Text PDF"],
                },
            ]
        }
    }
    meta_payload = {
        "files": [
            {"name": "Dune.epub", "format": "EPUB", "size": "1024"},
            {"name": "Dune.pdf", "format": "Text PDF", "size": "2048"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/advancedsearch.php":
            return httpx.Response(200, json=search_payload)
        if request.url.path == "/metadata/public_dune":
            return httpx.Response(200, json=meta_payload)
        return httpx.Response(404)

    async with _client(handler) as client:
        connector = InternetArchiveConnector(client)
        works = await connector.search("dune", limit=5, offset=0)
    assert [work.id for work in works] == [
        "internetarchive:public_dune",
        "internetarchive:lending_copy",
    ]
    assert [asset.format for asset in works[0].assets] == ["epub", "pdf"]
    assert works[1].assets == []


async def test_openlibrary_top_subject_parses_authors_and_cover_id() -> None:
    payload = {
        "works": [
            {
                "key": "/works/OL1317211W",
                "title": "Meditations",
                "cover_id": 211529,
                "first_publish_year": 1626,
                "authors": [{"key": "/authors/OL133986A", "name": "Marcus Aurelius"}],
                "ia": "marcusaureliusan00marcrich",
            }
        ]
    }

    async with _client(lambda request: httpx.Response(200, json=payload)) as client:
        connector = OpenLibraryConnector(client)
        works = await connector.top(limit=5, offset=0, category="self-help")
    assert len(works) == 1
    assert works[0].authors == ["Marcus Aurelius"]
    assert works[0].cover == "https://covers.openlibrary.org/b/id/211529-L.jpg"
    assert works[0].identifiers["archive"] == "marcusaureliusan00marcrich"
