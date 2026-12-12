from __future__ import annotations

import httpx

from .config import settings
from .connectors.arxiv import ArxivConnector
from .connectors.base import Connector
from .connectors.crossref import CrossrefConnector
from .connectors.doaj import DoajConnector
from .connectors.googlebooks import GoogleBooksConnector
from .connectors.gutendex import GutendexConnector
from .connectors.internetarchive import InternetArchiveConnector
from .connectors.libgen import LibGenConnector
from .connectors.librivox import LibriVoxConnector
from .connectors.mangadex import MangaDexConnector
from .connectors.openalex import OpenAlexConnector
from .connectors.openlibrary import OpenLibraryConnector
from .connectors.opentextbooks import OpenTextbooksConnector
from .connectors.planetebooks import PlanetEbooksConnector
from .connectors.standardebooks import StandardEbooksConnector
from .connectors.wikisource import WikisourceConnector

CONNECTOR_CLASSES: tuple[type[Connector], ...] = (
    GutendexConnector,
    OpenLibraryConnector,
    StandardEbooksConnector,
    GoogleBooksConnector,
    InternetArchiveConnector,
    OpenTextbooksConnector,
    PlanetEbooksConnector,
    LibriVoxConnector,
    MangaDexConnector,
    WikisourceConnector,
    OpenAlexConnector,
    CrossrefConnector,
    DoajConnector,
    ArxivConnector,
    LibGenConnector,
)


def build_connectors(client: httpx.AsyncClient) -> list[Connector]:
    connectors: list[Connector] = []
    for cls in CONNECTOR_CLASSES:
        enabled = cls.enabled
        if cls is LibGenConnector:
            enabled = enabled or settings.enable_libgen
        if not enabled or cls.id in settings.disabled_sources:
            continue
        connectors.append(cls(client))
    return connectors
