from __future__ import annotations

import logging
from collections.abc import Sequence

import httpx

from app.core.config import Settings
from app.ingestion.normalize import normalize_doi
from app.sources.base import SourceError
from app.sources.http_utils import request_json

logger = logging.getLogger(__name__)

OPENALEX_WORKS = "https://api.openalex.org/works"


def reconstruct_abstract(inverted_index: dict[str, list[int]] | None) -> str | None:
    """Rebuild plain text from OpenAlex's abstract_inverted_index."""
    if not inverted_index:
        return None
    positioned: list[tuple[int, str]] = []
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int):
                positioned.append((pos, str(word)))
    if not positioned:
        return None
    positioned.sort(key=lambda pair: pair[0])
    text = " ".join(word for _, word in positioned)
    return " ".join(text.split()) or None


class OpenAlexEnricher:
    name = "openalex"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client

    async def fetch_abstracts(self, dois: Sequence[str], *, chunk_size: int = 25) -> dict[str, str | None]:
        """Look up abstracts by DOI. Raises SourceError on transport failure."""
        normalized = [normalize_doi(d) for d in dois]
        wanted = [d for d in dict.fromkeys(normalized) if d]
        result: dict[str, str | None] = {d: None for d in wanted}
        if not wanted:
            return result
        own_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self.settings.http_timeout_seconds,
            headers={"User-Agent": self.settings.resolved_user_agent},
            trust_env=self.settings.http_trust_env,
        )
        try:
            for start in range(0, len(wanted), chunk_size):
                chunk = wanted[start : start + chunk_size]
                params: dict[str, object] = {
                    "filter": "doi:" + "|".join(f"https://doi.org/{d}" for d in chunk),
                    "per-page": len(chunk),
                    "select": "id,doi,abstract_inverted_index",
                }
                if self.settings.openalex_mailto:
                    params["mailto"] = self.settings.openalex_mailto
                data = await request_json(
                    client, OPENALEX_WORKS, params=params,
                    max_attempts=self.settings.http_max_retries + 1,
                )
                for work in data.get("results") or []:
                    doi = normalize_doi(work.get("doi"))
                    if not doi:
                        continue
                    abstract = reconstruct_abstract(work.get("abstract_inverted_index"))
                    if abstract:
                        result[doi] = abstract
        except httpx.HTTPError as exc:
            raise SourceError(f"OpenAlex network error: {exc}") from exc
        finally:
            if own_client and self._client is None:
                await client.aclose()
        found = sum(1 for v in result.values() if v)
        logger.info("OpenAlex abstract lookup: %d requested, %d found", len(wanted), found)
        return result
