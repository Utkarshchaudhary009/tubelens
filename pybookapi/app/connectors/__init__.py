from __future__ import annotations

from app.connectors.arxiv import ArxivConnector
from app.connectors.base import Connector, ConnectorError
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
from app.connectors.opentextbooks import OpenTextbooksConnector
from app.connectors.planetebooks import PlanetEbooksConnector
from app.connectors.standardebooks import StandardEbooksConnector
from app.connectors.wikisource import WikisourceConnector

__all__ = [
    "ArxivConnector",
    "Connector",
    "ConnectorError",
    "CrossrefConnector",
    "DoajConnector",
    "GoogleBooksConnector",
    "GutendexConnector",
    "InternetArchiveConnector",
    "LibGenConnector",
    "LibriVoxConnector",
    "MangaDexConnector",
    "OpenAlexConnector",
    "OpenLibraryConnector",
    "OpenTextbooksConnector",
    "PlanetEbooksConnector",
    "StandardEbooksConnector",
    "WikisourceConnector",
]
