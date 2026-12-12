from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from urllib.parse import quote

from .cache import TTLCache
from .config import settings
from .connectors._util import extract_arxiv, extract_doi, normalize_isbn
from .connectors.base import Connector, ConnectorError
from .models import CategoryInfo, Kind, SearchResponse, SourceInfo, SourceStatus, Work

CATEGORIES: tuple[CategoryInfo, ...] = (
    CategoryInfo(id="fiction", label="Fiction"),
    CategoryInfo(id="self-help", label="Self-Help"),
    CategoryInfo(id="business", label="Business"),
    CategoryInfo(id="finance", label="Finance & Money"),
    CategoryInfo(id="science", label="Science"),
    CategoryInfo(id="technology", label="Technology"),
    CategoryInfo(id="philosophy", label="Philosophy"),
    CategoryInfo(id="history", label="History"),
    CategoryInfo(id="fantasy", label="Fantasy & Sci-Fi"),
    CategoryInfo(id="classics", label="Classics"),
    CategoryInfo(id="mathematics", label="Mathematics"),
    CategoryInfo(id="comics", label="Comics & Manga"),
)

_UNIVERSAL_IDS = (
    "isbn",
    "doi",
    "arxiv",
    "gutenberg",
    "openlibrary",
    "lccn",
    "oclc",
    "md5",
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_WORDS = re.compile(r"[a-z0-9]+")


def _norm(value: str) -> str:
    return _NON_ALNUM.sub("", value.lower())


def _words(value: str | None) -> list[str]:
    return _WORDS.findall((value or "").casefold())


def dedupe_key(work: Work) -> str:
    for name in _UNIVERSAL_IDS:
        value = work.identifiers.get(name)
        if value:
            return f"{name}:{_norm(str(value))}"
    author = _norm(work.authors[0]) if work.authors else ""
    return f"title:{_norm(work.title)}|{author}"


def _fuzzy_key(work: Work) -> str:
    author = _norm(work.authors[0]) if work.authors else ""
    return f"{_norm(work.title)}|{author}"


def _interleave(groups: Sequence[Sequence[Work]]) -> list[Work]:
    out: list[Work] = []
    index = 0
    while True:
        added = False
        for group in groups:
            if index < len(group):
                out.append(group[index])
                added = True
        if not added:
            return out
        index += 1


def _merge(into: Work, extra: Work) -> None:
    known = {asset.url for asset in into.assets}
    for asset in extra.assets:
        if asset.url not in known:
            into.assets.append(asset)
            known.add(asset.url)
    into.cover = into.cover or extra.cover
    into.description = into.description or extra.description
    if not into.authors and extra.authors:
        into.authors = list(extra.authors)
    if into.year is None:
        into.year = extra.year
    if into.language is None:
        into.language = extra.language
    if into.publisher is None:
        into.publisher = extra.publisher
    if into.pages is None:
        into.pages = extra.pages
    if into.series is None:
        into.series = extra.series
    if into.source_url is None:
        into.source_url = extra.source_url
    for value in extra.isbn:
        if value not in into.isbn:
            into.isbn.append(value)
    for name, value in extra.identifiers.items():
        into.identifiers.setdefault(name, value)
    for subject in extra.subjects:
        if subject not in into.subjects:
            into.subjects.append(subject)


def dedupe(works: Iterable[Work]) -> list[Work]:
    seen: dict[str, Work] = {}
    fuzzy: dict[str, Work] = {}
    ordered: list[Work] = []

    def register(work: Work, target: Work) -> None:
        for name in _UNIVERSAL_IDS:
            value = work.identifiers.get(name)
            if value:
                seen.setdefault(f"{name}:{_norm(str(value))}", target)
        fuzzy.setdefault(_fuzzy_key(work), target)

    for work in works:
        key = dedupe_key(work)
        existing = seen.get(key)
        if existing is None:
            existing = fuzzy.get(_fuzzy_key(work))
        if existing is None:
            seen[key] = work
            register(work, work)
            ordered.append(work)
        else:
            _merge(existing, work)
            seen[key] = existing
            register(work, existing)
    return ordered


def _identifier_match(work: Work, query: str) -> bool:
    doi = extract_doi(query)
    if doi:
        value = work.identifiers.get("doi")
        return bool(value) and _norm(value) == _norm(doi)
    arxiv_id = extract_arxiv(query)
    if arxiv_id:
        value = work.identifiers.get("arxiv")
        return bool(value) and _norm(value).startswith(_norm(arxiv_id))
    isbn = normalize_isbn(query)
    if isbn:
        candidates = list(work.isbn)
        value = work.identifiers.get("isbn")
        if value:
            candidates.append(value)
        return any(normalize_isbn(candidate) == isbn for candidate in candidates)
    return False


def relevance_score(work: Work, query: str) -> float:
    tokens = set(_words(query))
    if not tokens:
        return 0.0
    if _identifier_match(work, query):
        return 1.0
    title = " ".join(_words(work.title))
    needle = " ".join(_words(query))
    title_tokens = set(_words(work.title))
    author_tokens = set(_words(" ".join(work.authors)))
    score = 0.55 * (len(tokens & title_tokens) / len(tokens))
    if author_tokens:
        score += 0.25 * (len(tokens & author_tokens) / len(tokens))
    if needle and title == needle:
        score = max(score, 1.0)
    elif needle and title.startswith(needle):
        score = max(score, 0.9)
    elif needle and needle in title:
        score = max(score, 0.8)
    if work.assets:
        score += 0.04
    if work.cover:
        score += 0.02
    return round(min(score, 1.0), 4)


def _attach_download_urls(work: Work) -> Work:
    encoded = quote(work.id, safe="")
    for index, asset in enumerate(work.assets):
        asset.download_url = f"/api/v1/download/{encoded}?index={index}"
    return work


def has_downloadable_asset(work: Work) -> bool:
    return any(asset.format.lower() != "html" for asset in work.assets)


def _matches_category(work: Work, category: str) -> bool:
    tokens = set(_words(category))
    if not tokens:
        return True
    haystack = " ".join(
        [
            *work.subjects,
            work.kind.value,
            work.title,
            work.description or "",
            work.series or "",
        ]
    )
    haystack_tokens = set(_words(haystack))
    if tokens & haystack_tokens:
        return True
    needle = category.strip().lower()
    return needle in haystack.lower()


def _language_key(value: str | None) -> str:
    return (value or "").strip().lower()[:2]


def _matches_filters(
    work: Work,
    *,
    year_from: int | None,
    year_to: int | None,
    language: str | None,
    downloadable: bool = False,
    formats: Sequence[str] | None = None,
    category: str | None = None,
) -> bool:
    if year_from is not None and (work.year is None or work.year < year_from):
        return False
    if year_to is not None and (work.year is None or work.year > year_to):
        return False
    if language and _language_key(work.language) != _language_key(language):
        return False
    if downloadable and not has_downloadable_asset(work):
        return False
    if formats:
        wanted = {fmt.strip().lower() for fmt in formats if fmt.strip()}
        if not any(asset.format.lower() in wanted for asset in work.assets):
            return False
    return not category or _matches_category(work, category)


class SearchService:
    def __init__(self, connectors: Sequence[Connector], cache: TTLCache) -> None:
        self.connectors = list(connectors)
        self.cache = cache
        self.by_id = {connector.id: connector for connector in self.connectors}

    def source_infos(self) -> list[SourceInfo]:
        return [
            SourceInfo(
                id=connector.id,
                kinds=list(connector.kinds),
                description=connector.description,
                enabled=connector.enabled,
            )
            for connector in self.connectors
        ]

    def categories(self) -> list[CategoryInfo]:
        return list(CATEGORIES)

    def _select(
        self,
        source_ids: Sequence[str] | None,
        kinds: Sequence[Kind] | None,
    ) -> list[Connector]:
        wanted = set(kinds) if kinds else None
        selected = []
        for connector in self.connectors:
            if source_ids and connector.id not in source_ids:
                continue
            if wanted and not wanted.intersection(connector.kinds):
                continue
            selected.append(connector)
        return selected

    async def _run_connector(
        self,
        connector: Connector,
        key: str,
        fetch: Callable[[], Awaitable[list[Work]]],
    ) -> tuple[list[Work], SourceStatus]:
        fail_key = f"{key}:failed"
        started = time.perf_counter()
        previous_failure = self.cache.peek(fail_key)
        if previous_failure is not None:
            return [], SourceStatus(
                source=connector.id,
                ok=False,
                elapsed_ms=0.0,
                error=str(previous_failure),
                cached=True,
            )
        cached = self.cache.peek(key) is not None

        async def run() -> list[Work]:
            return await asyncio.wait_for(fetch(), timeout=settings.source_timeout)

        try:
            works = await self.cache.get_or_set(key, settings.search_ttl, run)
            works = [work.model_copy(deep=True) for work in works]
            elapsed = (time.perf_counter() - started) * 1000
            return works, SourceStatus(
                source=connector.id,
                ok=True,
                count=len(works),
                elapsed_ms=round(elapsed, 2),
                cached=cached,
            )
        except TimeoutError:
            elapsed = (time.perf_counter() - started) * 1000
            message = f"timed out after {settings.source_timeout:.0f}s"
            self.cache.set(fail_key, settings.failure_ttl, message)
            return [], SourceStatus(
                source=connector.id,
                ok=False,
                elapsed_ms=round(elapsed, 2),
                error=message,
            )
        except Exception as exc:  # noqa: BLE001
            elapsed = (time.perf_counter() - started) * 1000
            message = str(exc) if isinstance(exc, ConnectorError) else (
                f"{type(exc).__name__}: {exc}"
            )
            self.cache.set(fail_key, settings.failure_ttl, message)
            return [], SourceStatus(
                source=connector.id,
                ok=False,
                elapsed_ms=round(elapsed, 2),
                error=message,
            )

    async def _enrich_missing_downloads(self, works: list[Work]) -> None:
        providers = [
            self.by_id[name]
            for name in ("libgen", "internetarchive")
            if name in self.by_id
        ]
        if not providers:
            return
        targets = [
            work
            for work in works
            if work.source == "openlibrary" and not has_downloadable_asset(work)
        ][:6]
        if not targets:
            return

        def title_matches(expected: str, candidate: str) -> bool:
            want = [tok for tok in _words(expected) if len(tok) > 2] or _words(expected)
            have = set(_words(candidate))
            return bool(want) and all(tok in have for tok in want[:4])

        async def resolve_one(work: Work) -> None:
            author = work.authors[0] if work.authors else ""
            query = f"{work.title} {author}".strip()
            for provider in providers:
                key = f"resolve:{provider.id}:{query.lower()}"
                found, status = await self._run_connector(
                    provider,
                    key,
                    lambda p=provider, q=query: p.search(q, limit=4, offset=0),
                )
                if not status.ok or not found:
                    continue
                for candidate in found:
                    _attach_download_urls(candidate)
                    if has_downloadable_asset(candidate) and title_matches(
                        work.title, candidate.title
                    ):
                        _merge(work, candidate)
                        return

        await asyncio.gather(*(resolve_one(work) for work in targets))

    async def _fanout(
        self,
        *,
        label: str,
        limit: int,
        offset: int,
        source_ids: Sequence[str] | None,
        kinds: Sequence[Kind] | None,
        sort: str,
        year_from: int | None,
        year_to: int | None,
        language: str | None,
        downloadable: bool,
        formats: Sequence[str] | None,
        filter_category: str | None,
        score_query: str | None,
        call_for: Callable[[Connector, int], tuple[str, Callable[[], Awaitable[list[Work]]]]],
    ) -> SearchResponse:
        selected = self._select(source_ids, kinds)
        warnings: list[str] = []
        if not selected:
            return SearchResponse(
                query=label,
                total=0,
                limit=limit,
                offset=offset,
                next_offset=None,
                results=[],
                sources=[],
                warnings=["no source matched the requested filters"],
            )
        if offset >= settings.max_fetch:
            return SearchResponse(
                query=label,
                total=0,
                limit=limit,
                offset=offset,
                next_offset=None,
                results=[],
                sources=[],
                warnings=[
                    (
                        f"offset {offset} exceeds the federated fetch cap "
                        f"({settings.max_fetch}); narrow the query instead"
                    )
                ],
            )
        need = min(offset + limit, settings.max_fetch)
        tasks = []
        for connector in selected:
            cache_key, fetcher = call_for(connector, need)
            tasks.append(self._run_connector(connector, cache_key, fetcher))
        outcomes = await asyncio.gather(*tasks)
        groups: list[list[Work]] = []
        statuses: list[SourceStatus] = []
        wanted = set(kinds) if kinds else None
        for works, status in outcomes:
            if wanted:
                works = [work for work in works if work.kind in wanted]
            groups.append(works)
            statuses.append(status)
        for group in groups:
            for work in group:
                _attach_download_urls(work)
        merged = dedupe(_interleave(groups))
        if source_ids is None and (downloadable or score_query is None):
            await self._enrich_missing_downloads(merged)
        for index, work in enumerate(merged):
            if score_query:
                work.score = relevance_score(work, score_query)
            else:
                base = max(0.5, 1.0 - index * 0.008)
                boost = 0.04 if has_downloadable_asset(work) else 0.0
                work.score = round(min(base + boost, 1.0), 4)
        if (
            year_from is not None
            or year_to is not None
            or language
            or downloadable
            or formats
            or filter_category
        ):
            merged = [
                work
                for work in merged
                if _matches_filters(
                    work,
                    year_from=year_from,
                    year_to=year_to,
                    language=language,
                    downloadable=downloadable,
                    formats=formats,
                    category=filter_category,
                )
            ]
        if sort == "relevance":
            merged.sort(key=lambda work: work.score or 0.0, reverse=True)
        total = len(merged)
        page = merged[offset : offset + limit]
        next_offset = offset + limit if offset + limit < total else None
        failed = [status.source for status in statuses if not status.ok]
        if failed:
            warnings.append(
                f"{len(failed)} source(s) failed ({', '.join(failed)}); "
                "results may be partial"
            )
        return SearchResponse(
            query=label,
            total=total,
            limit=limit,
            offset=offset,
            next_offset=next_offset,
            results=page,
            sources=statuses,
            warnings=warnings,
        )

    async def search(
        self,
        query: str = "",
        *,
        limit: int,
        offset: int,
        source_ids: Sequence[str] | None = None,
        kinds: Sequence[Kind] | None = None,
        sort: str = "relevance",
        year_from: int | None = None,
        year_to: int | None = None,
        language: str | None = None,
        category: str | None = None,
        downloadable: bool = False,
        formats: Sequence[str] | None = None,
    ) -> SearchResponse:
        clean_query = query.strip()
        clean_category = category.strip() if category else None
        if not clean_query and clean_category:
            return await self.top(
                limit=limit,
                offset=offset,
                source_ids=source_ids,
                kinds=kinds,
                year_from=year_from,
                year_to=year_to,
                language=language,
                category=clean_category,
                downloadable=downloadable,
                formats=formats,
            )
        return await self._fanout(
            label=clean_query,
            limit=limit,
            offset=offset,
            source_ids=source_ids,
            kinds=kinds,
            sort=sort,
            year_from=year_from,
            year_to=year_to,
            language=language,
            downloadable=downloadable,
            formats=formats,
            filter_category=clean_category,
            score_query=clean_query,
            call_for=lambda connector, need: (
                f"search:{connector.id}:{clean_query.lower()}:{need}",
                lambda c=connector, n=need: c.search(clean_query, limit=n, offset=0),
            ),
        )

    async def top(
        self,
        *,
        limit: int,
        offset: int,
        source_ids: Sequence[str] | None = None,
        kinds: Sequence[Kind] | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        language: str | None = None,
        category: str | None = None,
        downloadable: bool = False,
        formats: Sequence[str] | None = None,
    ) -> SearchResponse:
        clean_category = category.strip() if category else None
        label = clean_category or "top"
        return await self._fanout(
            label=label,
            limit=limit,
            offset=offset,
            source_ids=source_ids,
            kinds=kinds,
            sort="interleave",
            year_from=year_from,
            year_to=year_to,
            language=language,
            downloadable=downloadable,
            formats=formats,
            filter_category=None,
            score_query=None,
            call_for=lambda connector, need: (
                f"top:{connector.id}:{(clean_category or 'all').lower()}:{need}",
                lambda c=connector, n=need: c.top(
                    limit=n, offset=0, category=clean_category
                ),
            ),
        )

    async def detail(self, work_id: str) -> Work | None:
        source, _, external = work_id.partition(":")
        if not source or not external:
            raise ValueError(f"invalid work id {work_id!r}; expected source:id")
        connector = self.by_id.get(source)
        if connector is None:
            raise KeyError(source)
        key = f"detail:{work_id}"

        async def run() -> Work | None:
            return await asyncio.wait_for(
                connector.detail(external), timeout=settings.source_timeout
            )

        work = await self.cache.get_or_set(key, settings.detail_ttl, run)
        return _attach_download_urls(work) if work is not None else None
