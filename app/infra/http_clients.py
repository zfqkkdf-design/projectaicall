from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import Settings
from app.infra.http_policy import build_default_timeout


logger = logging.getLogger(__name__)

_async_client: httpx.AsyncClient | None = None
_client: httpx.Client | None = None


def get_shared_async_client(settings: Settings) -> httpx.AsyncClient:
    global _async_client
    if _async_client is not None:
        return _async_client
    timeout = build_default_timeout(
        connect=settings.external_http_connect_timeout_seconds,
        read=settings.external_http_read_timeout_seconds,
        write=settings.external_http_write_timeout_seconds,
        pool=settings.external_http_pool_timeout_seconds,
    )
    _async_client = httpx.AsyncClient(timeout=timeout)
    return _async_client


def get_shared_client(settings: Settings) -> httpx.Client:
    global _client
    if _client is not None:
        return _client
    timeout = build_default_timeout(
        connect=settings.external_http_connect_timeout_seconds,
        read=settings.external_http_read_timeout_seconds,
        write=settings.external_http_write_timeout_seconds,
        pool=settings.external_http_pool_timeout_seconds,
    )
    _client = httpx.Client(timeout=timeout)
    return _client


async def aclose_shared_http_clients() -> None:
    global _async_client, _client
    client = _client
    async_client = _async_client
    _client = None
    _async_client = None
    if client is not None:
        try:
            client.close()
        except Exception:
            logger.exception("failed_closing_httpx_client")
    if async_client is not None:
        try:
            await async_client.aclose()
        except Exception:
            logger.exception("failed_closing_httpx_async_client")


def dump_shared_client_state() -> dict[str, Any]:
    return {"sync_client_initialized": _client is not None, "async_client_initialized": _async_client is not None}

