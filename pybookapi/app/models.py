from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Kind(str, Enum):
    book = "book"
    audiobook = "audiobook"
    comics = "comics"
    paper = "paper"
    article = "article"
    magazine = "magazine"


class Asset(BaseModel):
    format: str = Field(description="epub, pdf, mobi, azw3, cbz, m4b, mp3, txt, html, ...")
    url: str
    download_url: str | None = Field(
        default=None, description="API proxy URL that streams this asset"
    )
    size: int | None = None
    checksum: str | None = None
    language: str | None = None


class Work(BaseModel):
    id: str = Field(description="Opaque canonical id: source:externalId")
    source: str
    kind: Kind
    title: str
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    language: str | None = None
    publisher: str | None = None
    pages: int | None = None
    series: str | None = None
    isbn: list[str] = Field(default_factory=list)
    cover: str | None = None
    description: str | None = None
    subjects: list[str] = Field(default_factory=list)
    identifiers: dict[str, str] = Field(default_factory=dict)
    assets: list[Asset] = Field(default_factory=list)
    source_url: str | None = None
    license: str | None = None
    score: float | None = None
    raw: dict[str, Any] | None = Field(default=None, exclude=True)


class SourceStatus(BaseModel):
    source: str
    ok: bool
    count: int = 0
    elapsed_ms: float = 0.0
    error: str | None = None
    cached: bool = False


class SearchResponse(BaseModel):
    query: str
    total: int = Field(description="Deduplicated items fetched from the selected sources")
    limit: int
    offset: int
    next_offset: int | None = None
    results: list[Work]
    sources: list[SourceStatus]
    warnings: list[str] = Field(default_factory=list)


class SourceInfo(BaseModel):
    id: str
    kinds: list[Kind]
    description: str
    enabled: bool


class CategoryInfo(BaseModel):
    id: str
    label: str
