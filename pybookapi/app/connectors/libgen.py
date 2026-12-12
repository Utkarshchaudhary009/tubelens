from __future__ import annotations

import html as html_lib
import re
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from ..config import settings
from ..models import Asset, Kind, Work
from ._util import title_rank, year_of
from .base import Connector, ConnectorError

_SIZE = re.compile(r"([\d.]+)\s*(B|KB|MB|GB)", re.IGNORECASE)
_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
_ISBN = re.compile(r"\b(?:97[89]\d{10}|\d{9}[\dXx])\b")


def _size_bytes(text: str | None) -> int | None:
    if not text:
        return None
    match = _SIZE.search(text)
    if not match:
        return None
    value = float(match.group(1))
    return int(value * _UNITS[match.group(2).upper()])


def _pages(text: str | None) -> int | None:
    numbers = [int(value) for value in re.findall(r"\d+", text or "")]
    return numbers[-1] if numbers and numbers[-1] > 0 else None


def _title(cell) -> str | None:  # type: ignore[no-untyped-def]
    for anchor in cell.find_all("a", href=True):
        if "edition.php" not in anchor["href"]:
            continue
        text = anchor.get_text(" ", strip=True)
        if text and not _ISBN.fullmatch(text.replace(" ", "")):
            return text
    text = cell.get_text(" ", strip=True)
    return text or None


class LibGenConnector(Connector):
    id = "libgen"
    kinds = (Kind.book, Kind.paper, Kind.magazine)
    description = "LibGen HTML search (unofficial mirror; disabled unless enabled)"
    enabled = False

    @property
    def base(self) -> str:
        return f"https://{settings.libgen_mirror}"

    @staticmethod
    def _cells(row) -> list[str]:  # type: ignore[no-untyped-def]
        return [cell.get_text(" ", strip=True) for cell in row.find_all("td")]

    @staticmethod
    def _field(soup: BeautifulSoup, name: str) -> str | None:
        for strong in soup.find_all("strong"):
            label = strong.get_text(" ", strip=True).rstrip(":").casefold()
            if label != name.casefold():
                continue
            parent = strong.parent
            if parent is None:
                continue
            if parent.name == "label" and parent.parent is not None:
                parent = parent.parent
            raw = parent.get_text(" ", strip=True)
            text = raw[len(strong.get_text(" ", strip=True)) :].strip(" :;")
            if text:
                return text
        return None

    async def detail(self, external_id: str) -> Work | None:
        if re.fullmatch(r"\d+", external_id):
            url = f"{self.base}/edition.php?id={external_id}"
        else:
            url = f"{self.base}/index.php?md5={external_id}"
        html = await self._get_text(url)
        soup = BeautifulSoup(html, "html.parser")
        title = self._field(soup, "Title")
        if not title:
            return None
        author = self._field(soup, "Author(s)")
        publisher = self._field(soup, "Publisher")
        series = self._field(soup, "Series")
        language = self._field(soup, "Language")
        isbn_text = self._field(soup, "ISBN") or ""
        isbn = _ISBN.findall(isbn_text)
        edition = self._field(soup, "Edition ID")
        md5 = external_id if re.fullmatch(r"[a-f0-9]{32}", external_id) else None
        edition_url = None
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if "edition.php?id=" in href:
                edition_url = urljoin(self.base + "/", href)
                if edition is None:
                    edition = parse_qs(urlparse(href).query).get("id", [None])[0]
            if md5 is None and "md5=" in href:
                md5 = parse_qs(urlparse(href).query).get("md5", [None])[0]
        tags_parent = None
        for strong in soup.find_all("strong"):
            if strong.get_text(" ", strip=True).rstrip(":").casefold() == "tags":
                tags_parent = strong.parent
                if tags_parent is not None and tags_parent.name == "label":
                    tags_parent = tags_parent.parent
                break
        subjects = []
        if tags_parent is not None:
            subjects = [
                anchor.get_text(" ", strip=True)
                for anchor in tags_parent.find_all("a")
                if anchor.get_text(" ", strip=True)
            ]
        description = None
        json_link = soup.find(
            "a",
            href=lambda href: href
            and "json.php" in href
            and ("ids=" in href or "md5=" in href),
        )
        if json_link is not None:
            try:
                payload = await self._get_json(
                    urljoin(self.base + "/", json_link["href"])
                )
                record = next(iter(payload.values()), {})
                for extra in (record.get("add") or {}).values():
                    if extra.get("name_en") == "Description" and extra.get("value"):
                        description = BeautifulSoup(
                            html_lib.unescape(extra["value"]), "html.parser"
                        ).get_text(" ", strip=True)
                        break
            except ConnectorError:
                description = None
        page_text = soup.get_text("\n", strip=True)
        size_match = re.search(r"Size:\s*[^\n(]*\((\d+)\s*B\)", page_text)
        ext_match = re.search(r"Extension:\s*([A-Za-z0-9]+)", page_text)
        cover_tag = soup.select_one('img[src*="/covers/"]')
        cover = urljoin(self.base + "/", cover_tag["src"]) if cover_tag else None
        assets: list[Asset] = []
        if md5:
            assets.append(
                Asset(
                    format=(ext_match.group(1).lower() if ext_match else "bin"),
                    url=f"{self.base}/get.php?md5={md5}",
                    size=int(size_match.group(1)) if size_match else None,
                    checksum=md5,
                )
            )
        identifiers = {**({"md5": md5} if md5 else {})}
        if edition:
            identifiers["libgen"] = edition
        if isbn:
            identifiers["isbn"] = isbn[0]
        return Work(
            id=f"libgen:{edition or md5 or title}",
            source="libgen",
            kind=Kind.book,
            title=title,
            authors=[author] if author else [],
            year=year_of(self._field(soup, "Year")),
            language=language,
            publisher=publisher,
            series=series,
            isbn=isbn,
            cover=cover,
            description=description,
            subjects=subjects,
            identifiers=identifiers,
            assets=assets,
            source_url=edition_url or url,
            license="unofficial",
        )

    async def _search_mirror(self, base: str, query: str, fetch: int) -> str:
        params: list[tuple[str, str]] = [
            ("req", query),
            ("res", str(fetch)),
            ("columns[]", "t"),
            ("columns[]", "a"),
            ("columns[]", "s"),
            ("columns[]", "y"),
            ("columns[]", "p"),
            ("columns[]", "i"),
            ("objects[]", "f"),
            ("objects[]", "e"),
            ("topics[]", "l"),
            ("topics[]", "f"),
        ]
        return await self._get_text(f"{base}/index.php", params=params)

    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        fetch = min(max((offset + limit) * 4, 50), 100)
        mirrors = list(
            dict.fromkeys([self.base, "https://libgen.vg", "https://libgen.bz"])
        )
        html = ""
        last_err: ConnectorError | None = None
        for mirror in mirrors:
            try:
                html = await self._search_mirror(mirror, query, fetch)
                break
            except ConnectorError as exc:
                last_err = exc
        else:
            if last_err is not None:
                raise last_err
        soup = BeautifulSoup(html, "html.parser")
        table = soup.select_one("table#tablelibgen") or soup.find("table")
        if table is None:
            raise ConnectorError("libgen: no results table (mirror or layout changed)")
        headers = [
            th.get_text(" ", strip=True).lower()
            for th in (table.find("thead").find_all("th") if table.find("thead") else [])
        ]

        def index_of(*names: str) -> int | None:
            for position, header in enumerate(headers):
                if any(name in header for name in names):
                    return position
            return None

        i_title = index_of("title")
        i_author = index_of("author")
        i_publisher = index_of("publisher")
        i_year = index_of("year")
        i_lang = index_of("language")
        i_pages = index_of("pages")
        i_size = index_of("size")
        i_ext = index_of("extension", "ext.")
        works: list[Work] = []
        for row in table.find_all("tr"):
            cells = self._cells(row)
            if len(cells) < 5:
                continue
            title_cell = (
                row.find_all("td")[i_title]
                if i_title is not None and i_title < len(cells)
                else None
            )
            title = _title(title_cell) if title_cell is not None else None
            if not title or title.lower() == "title":
                continue
            md5 = None
            detail_url = None
            edition_id = None
            for anchor in row.find_all("a", href=True):
                href = anchor["href"]
                query_params = parse_qs(urlparse(href).query)
                if "md5" in query_params:
                    md5 = query_params["md5"][0]
                if "edition.php" in href:
                    edition_id = query_params.get("id", [None])[0]
                    if detail_url is None:
                        detail_url = urljoin(self.base + "/", href)
            author = (
                cells[i_author] if i_author is not None and i_author < len(cells) else None
            )
            publisher = (
                cells[i_publisher]
                if i_publisher is not None and i_publisher < len(cells)
                else None
            )
            extension = (
                cells[i_ext] if i_ext is not None and i_ext < len(cells) else None
            ) or "bin"
            size_text = (
                cells[i_size] if i_size is not None and i_size < len(cells) else None
            )
            isbn = _ISBN.findall(title_cell.get_text(" ", strip=True) if title_cell else "")
            series_tag = title_cell.find("b") if title_cell is not None else None
            series = series_tag.get_text(" ", strip=True) if series_tag else None
            if series == title:
                series = None
            identifiers = {**({"md5": md5} if md5 else {})}
            if edition_id:
                identifiers["libgen"] = edition_id
            if isbn:
                identifiers["isbn"] = isbn[0]
            assets: list[Asset] = []
            if md5:
                assets.append(
                    Asset(
                        format=extension.lower(),
                        url=f"{self.base}/get.php?md5={md5}",
                        size=_size_bytes(size_text),
                        checksum=md5,
                    )
                )
            works.append(
                Work(
                    id=f"libgen:{edition_id or md5 or title}",
                    source="libgen",
                    kind=Kind.book,
                    title=title,
                    authors=[author] if author else [],
                    year=year_of(
                        cells[i_year] if i_year is not None and i_year < len(cells) else None
                    ),
                    language=(
                        cells[i_lang]
                        if i_lang is not None and i_lang < len(cells)
                        else None
                    ),
                    publisher=publisher or None,
                    pages=_pages(
                        cells[i_pages]
                        if i_pages is not None and i_pages < len(cells)
                        else None
                    ),
                    series=series,
                    isbn=isbn,
                    identifiers=identifiers,
                    assets=assets,
                    source_url=detail_url,
                    license="unofficial",
                )
            )
        works.sort(
            key=lambda work: (
                title_rank(work.title, query),
                0
                if (work.language or "").strip().lower().startswith("en")
                else 1,
                0
                if any(asset.format in {"epub", "pdf"} for asset in work.assets)
                else 1,
                len(work.title),
            )
        )
        return works[offset : offset + limit]
