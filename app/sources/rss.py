from __future__ import annotations

import logging
import re
from datetime import datetime

import feedparser
import httpx

from app.core.config import Settings
from app.ingestion.normalize import clean_markup
from app.sources.base import RSSOnlineItem, SourceError
from app.sources.http_utils import request_text

logger = logging.getLogger(__name__)

_AVAILABLE_ONLINE_RE = re.compile(r"Available online\s+(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", re.IGNORECASE)
_AUTHOR_RE = re.compile(r"Author\(s\):\s*(.+)$", re.IGNORECASE)


class ScienceDirectRSS:
    """Reads ScienceDirect's public RSS feed.

    Only entries explicitly labelled "Available online <date>" are treated as
    online-first signals. Issue-dated entries are ignored for date overrides.
    """

    name = "sciencedirect-rss"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client

    async def fetch_available_online(self, url: str) -> list[RSSOnlineItem]:
        own_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self.settings.http_timeout_seconds,
            headers={"User-Agent": self.settings.resolved_user_agent},
            trust_env=self.settings.http_trust_env,
        )
        try:
            xml = await request_text(
                client, url, max_attempts=self.settings.http_max_retries + 1
            )
        except httpx.HTTPError as exc:
            raise SourceError(f"RSS network error: {exc}") from exc
        finally:
            if own_client and self._client is None:
                await client.aclose()
        parsed = feedparser.parse(xml)
        items: list[RSSOnlineItem] = []
        for entry in parsed.entries:
            title = clean_markup(entry.get("title"))
            if not title:
                continue
            description = entry.get("summary") or entry.get("description") or ""
            plain = clean_markup(description)
            match = _AVAILABLE_ONLINE_RE.search(plain)
            if not match:
                continue
            day, month_name, year = match.groups()
            try:
                online_date = datetime.strptime(f"{day} {month_name} {year}", "%d %B %Y").date()
            except ValueError:
                continue
            link = entry.get("link")
            if isinstance(link, str):
                link = link.split("?dgcid=", 1)[0]
            authors: tuple[str, ...] = ()
            author_match = _AUTHOR_RE.search(plain)
            if author_match:
                names = [n.strip() for n in author_match.group(1).split(",") if n.strip()]
                authors = tuple(names)
            items.append(
                RSSOnlineItem(
                    title=title,
                    online_date=online_date,
                    url=link if isinstance(link, str) else None,
                    authors=authors,
                    raw={"summary": plain, "link": link if isinstance(link, str) else None},
                )
            )
        logger.info("ScienceDirect RSS %s -> %d available-online items", url, len(items))
        return items
