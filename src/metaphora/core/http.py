"""HTTP with sensible retries, shared by every plugin."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import httpx

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


class HttpError(RuntimeError):
    def __init__(
        self, message: str, status: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def retry_after_seconds(resp: httpx.Response) -> float | None:
    """The Retry-After header as seconds, if the server sent a usable one."""
    value = resp.headers.get("Retry-After")
    if value and value.strip().isdigit():
        return float(value.strip())
    return None


def new_client() -> httpx.AsyncClient:
    from metaphora import __version__

    return httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        headers={"User-Agent": f"Metaphora/{__version__}"},
        follow_redirects=True,
    )


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    attempts: int = 5,
    max_wait: float = 60.0,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request, retrying rate limits, server errors and dropped connections.

    429 responses honour Retry-After. Everything else backs off exponentially with jitter.
    The response is returned as-is otherwise; callers decide what a 4xx means.
    """
    delay = 1.0
    for attempt in range(1, attempts + 1):
        try:
            resp = await client.request(method, url, **kwargs)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            if attempt == attempts:
                raise HttpError(f"{method} {url}: {exc.__class__.__name__}: {exc}") from exc
            wait = delay
        else:
            if resp.status_code not in RETRY_STATUS or attempt == attempts:
                return resp
            retry_after = retry_after_seconds(resp)
            if resp.status_code == 429 and retry_after is not None and retry_after > max_wait:
                # A long lockout: retrying every minute only prolongs it. Hand the 429 back
                # (with Retry-After intact) so the caller can back off properly.
                log.warning(
                    "%s %s rate-limited; server says retry in %.0fs", method, url, retry_after
                )
                return resp
            wait = retry_after if retry_after is not None else delay
        wait = min(wait, max_wait) + random.uniform(0, 0.5)
        log.info("Retrying %s %s in %.1fs (attempt %d/%d)", method, url, wait, attempt, attempts)
        await asyncio.sleep(wait)
        delay = min(delay * 2, max_wait)
    raise AssertionError("unreachable")
