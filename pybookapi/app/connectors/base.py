from __future__ import annotations

import abc
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from ..models import Kind, Work


class ConnectorError(Exception):
    """Upstream failure that should degrade gracefully."""


class Connector(abc.ABC):
    id: str
    kinds: tuple[Kind, ...] = (Kind.book,)
    description: str = ""
    enabled: bool = True

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def _get(
        self,
        url: str,
        *,
        params: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            resp = await self.client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as exc:
            raise ConnectorError(f"{self.id}: {type(exc).__name__}: {exc}") from exc

    async def _get_json(
        self,
        url: str,
        *,
        params: Any = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        resp = await self._get(url, params=params, headers=headers)
        try:
            return resp.json()
        except ValueError as exc:
            raise ConnectorError(f"{self.id}: invalid JSON from {url}") from exc

    async def _get_text(
        self,
        url: str,
        *,
        params: Any = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        resp = await self._get(url, params=params, headers=headers)
        return resp.text

    async def _get_xml(
        self,
        url: str,
        *,
        params: Any = None,
        headers: dict[str, str] | None = None,
    ) -> ET.Element:
        text = await self._get_text(url, params=params, headers=headers)
        try:
            return ET.fromstring(text)
        except ET.ParseError as exc:
            raise ConnectorError(f"{self.id}: invalid XML from {url}") from exc

    @abc.abstractmethod
    async def search(self, query: str, *, limit: int, offset: int) -> list[Work]:
        ...

    async def top(
        self, *, limit: int, offset: int, category: str | None = None
    ) -> list[Work]:
        return await self.search(category or "classics", limit=limit, offset=offset)

    async def detail(self, external_id: str) -> Work | None:
        return None
