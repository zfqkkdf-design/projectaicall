from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Callable, Iterable

import httpx


logger = logging.getLogger(__name__)


def build_default_timeout(
    *,
    connect: float,
    read: float,
    write: float,
    pool: float,
) -> httpx.Timeout:
    return httpx.Timeout(connect=connect, read=read, write=write, pool=pool)


def _should_retry_status(status_code: int, retry_statuses: set[int]) -> bool:
    return status_code in retry_statuses or 500 <= status_code <= 599


def _sleep_seconds(base: float, attempt: int, *, jitter: float) -> float:
    scaled = base * (2 ** max(0, attempt - 1))
    return scaled + random.random() * jitter


async def async_request_with_retries(
    *,
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    json_body: Any | None = None,
    content: bytes | None = None,
    timeout: httpx.Timeout | float | None = None,
    max_attempts: int,
    backoff_base_seconds: float,
    jitter_seconds: float,
    retry_statuses: Iterable[int] = (408, 409, 425, 429, 502, 503, 504),
    label: str | None = None,
) -> httpx.Response:
    retry_status_set = {int(code) for code in retry_statuses}
    last_exc: Exception | None = None
    last_response: httpx.Response | None = None

    for attempt in range(1, max(1, max_attempts) + 1):
        start = time.perf_counter()
        try:
            response = await client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                content=content,
                timeout=timeout,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            duration_ms = (time.perf_counter() - start) * 1000
            logger.warning(
                "external_call_failed",
                extra={
                    "label": label,
                    "method": method,
                    "url": url,
                    "attempt": attempt,
                    "duration_ms": duration_ms,
                    "error": type(exc).__name__,
                },
            )
            if attempt >= max_attempts:
                raise
            await asyncio.sleep(_sleep_seconds(backoff_base_seconds, attempt, jitter=jitter_seconds))
            continue

        duration_ms = (time.perf_counter() - start) * 1000
        if response.status_code >= 400 and _should_retry_status(response.status_code, retry_status_set):
            last_response = response
            logger.warning(
                "external_call_retry_status",
                extra={
                    "label": label,
                    "method": method,
                    "url": url,
                    "attempt": attempt,
                    "duration_ms": duration_ms,
                    "status_code": response.status_code,
                },
            )
            if attempt >= max_attempts:
                return response
            retry_after = response.headers.get("retry-after")
            try:
                retry_after_seconds = float(retry_after) if retry_after else None
            except (TypeError, ValueError):
                retry_after_seconds = None
            sleep_seconds = (
                retry_after_seconds
                if isinstance(retry_after_seconds, (int, float)) and retry_after_seconds > 0
                else _sleep_seconds(backoff_base_seconds, attempt, jitter=jitter_seconds)
            )
            await asyncio.sleep(sleep_seconds)
            continue

        logger.info(
            "external_call_ok",
            extra={
                "label": label,
                "method": method,
                "url": url,
                "attempt": attempt,
                "duration_ms": duration_ms,
                "status_code": response.status_code,
            },
        )
        return response

    if last_response is not None:
        return last_response
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("async_request_with_retries reached unexpected terminal state")


def request_with_retries(
    *,
    client: httpx.Client,
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    json_body: Any | None = None,
    content: bytes | None = None,
    timeout: httpx.Timeout | float | None = None,
    max_attempts: int,
    backoff_base_seconds: float,
    jitter_seconds: float,
    retry_statuses: Iterable[int] = (408, 409, 425, 429, 502, 503, 504),
    label: str | None = None,
) -> httpx.Response:
    retry_status_set = {int(code) for code in retry_statuses}
    last_exc: Exception | None = None
    last_response: httpx.Response | None = None

    for attempt in range(1, max(1, max_attempts) + 1):
        start = time.perf_counter()
        try:
            response = client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                content=content,
                timeout=timeout,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            duration_ms = (time.perf_counter() - start) * 1000
            logger.warning(
                "external_call_failed",
                extra={
                    "label": label,
                    "method": method,
                    "url": url,
                    "attempt": attempt,
                    "duration_ms": duration_ms,
                    "error": type(exc).__name__,
                },
            )
            if attempt >= max_attempts:
                raise
            time.sleep(_sleep_seconds(backoff_base_seconds, attempt, jitter=jitter_seconds))
            continue

        duration_ms = (time.perf_counter() - start) * 1000
        if response.status_code >= 400 and _should_retry_status(response.status_code, retry_status_set):
            last_response = response
            logger.warning(
                "external_call_retry_status",
                extra={
                    "label": label,
                    "method": method,
                    "url": url,
                    "attempt": attempt,
                    "duration_ms": duration_ms,
                    "status_code": response.status_code,
                },
            )
            if attempt >= max_attempts:
                return response
            retry_after = response.headers.get("retry-after")
            try:
                retry_after_seconds = float(retry_after) if retry_after else None
            except (TypeError, ValueError):
                retry_after_seconds = None
            sleep_seconds = (
                retry_after_seconds
                if isinstance(retry_after_seconds, (int, float)) and retry_after_seconds > 0
                else _sleep_seconds(backoff_base_seconds, attempt, jitter=jitter_seconds)
            )
            time.sleep(sleep_seconds)
            continue

        logger.info(
            "external_call_ok",
            extra={
                "label": label,
                "method": method,
                "url": url,
                "attempt": attempt,
                "duration_ms": duration_ms,
                "status_code": response.status_code,
            },
        )
        return response

    if last_response is not None:
        return last_response
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("request_with_retries reached unexpected terminal state")

