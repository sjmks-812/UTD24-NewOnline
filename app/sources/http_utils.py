from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app.sources.base import SourceError

logger = logging.getLogger(__name__)


async def request_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """GET JSON with retry/backoff for transient failures."""
    attempts = max(1, max_attempts)
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            last_error = exc
        else:
            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise SourceError(f"Invalid JSON response from {url}: {exc}") from exc
                if not isinstance(data, dict):
                    raise SourceError(f"Unexpected JSON shape from {url}")
                return data
            if response.status_code in {429, 500, 502, 503, 504}:
                last_error = SourceError(f"HTTP {response.status_code} from {url}: {response.text[:200]}")
                if attempt < attempts - 1:
                    retry_after = response.headers.get("retry-after")
                    try:
                        delay = float(retry_after) if retry_after else float(2 ** attempt)
                    except ValueError:
                        delay = float(2 ** attempt)
                    await asyncio.sleep(min(delay, 30.0))
                continue
            raise SourceError(f"HTTP {response.status_code} from {url}: {response.text[:300]}")
        # Network exception path: back off before retrying.
        if attempt < attempts - 1:
            await asyncio.sleep(min(float(2 ** attempt), 30.0))
    raise SourceError(f"Request failed after {attempts} attempts: {url}: {last_error}")


async def request_text(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    max_attempts: int = 3,
) -> str:
    """GET text with retry/backoff for transient failures."""
    attempts = max(1, max_attempts)
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            last_error = exc
        else:
            if response.status_code == 200:
                return response.text
            if response.status_code in {429, 500, 502, 503, 504}:
                last_error = SourceError(f"HTTP {response.status_code} from {url}")
                if attempt < attempts - 1:
                    retry_after = response.headers.get("retry-after")
                    try:
                        delay = float(retry_after) if retry_after else float(2 ** attempt)
                    except ValueError:
                        delay = float(2 ** attempt)
                    await asyncio.sleep(min(delay, 30.0))
                continue
            raise SourceError(f"HTTP {response.status_code} from {url}: {response.text[:300]}")
        if attempt < attempts - 1:
            await asyncio.sleep(min(float(2 ** attempt), 30.0))
    raise SourceError(f"Request failed after {attempts} attempts: {url}: {last_error}")
