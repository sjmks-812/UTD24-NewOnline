from __future__ import annotations

import logging
from datetime import date
from typing import Any

import httpx

from app.core.config import Settings
from app.ingestion.normalize import (
    classify_research,
    clean_abstract,
    clean_markup,
    normalize_doi,
    normalize_title,
    parse_date_parts,
)
from app.sources.base import AuthorRecord, SourceError, SourceRecord
from app.sources.http_utils import request_json

logger = logging.getLogger(__name__)

CROSSREF_BASE = "https://api.crossref.org"
_SELECT_FIELDS = (
    "DOI,title,author,abstract,published-online,published-print,created,type,"
    "URL,container-title,volume,issue,page,ISSN,publisher"
)


class CrossrefSource:
    name = "crossref"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.settings.http_timeout_seconds,
            headers={"User-Agent": self.settings.resolved_user_agent},
            trust_env=self.settings.http_trust_env,
        )

    async def fetch(
        self,
        *,
        issn: str,
        start_date: date,
        end_date: date,
        mode: str = "online",
        rows: int = 200,
    ) -> list[SourceRecord]:
        """Fetch works for one journal and date window.

        mode ``online`` filters on Crossref published-online date.
        mode ``created`` filters on Crossref created date (used only as a
        discovery fallback for journals that do not deposit an online date).
        """
        if mode not in {"online", "created"}:
            raise ValueError(f"unsupported Crossref mode: {mode}")
        if mode == "online":
            date_filter = (
                f"from-online-pub-date:{start_date.isoformat()},"
                f"until-online-pub-date:{end_date.isoformat()}"
            )
        else:
            date_filter = (
                f"from-created-date:{start_date.isoformat()},"
                f"until-created-date:{end_date.isoformat()}"
            )

        records: list[SourceRecord] = []
        cursor = "*"
        url = f"{CROSSREF_BASE}/journals/{issn}/works"
        own_client = self._client is None
        client = self._new_client() if own_client else self._client
        try:
            for _page in range(200):  # generous runaway guard
                params: dict[str, Any] = {
                    "filter": date_filter,
                    "rows": rows,
                    "cursor": cursor,
                    "select": _SELECT_FIELDS,
                }
                if self.settings.crossref_mailto:
                    params["mailto"] = self.settings.crossref_mailto
                data = await request_json(
                    client, url, params=params, max_attempts=self.settings.http_max_retries + 1
                )
                message = data.get("message") or {}
                items = message.get("items") or []
                for item in items:
                    record = self._parse_work(item, mode=mode)
                    if record is not None:
                        records.append(record)
                if len(items) < rows:
                    break
                next_cursor = message.get("next-cursor")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            else:
                logger.warning("Crossref pagination exceeded guard for ISSN %s", issn)
        except httpx.HTTPError as exc:
            raise SourceError(f"Crossref network error for ISSN {issn}: {exc}") from exc
        finally:
            if own_client and self._client is None:
                await client.aclose()
        logger.info("Crossref %s %s..%s -> %d records", issn, start_date, end_date, len(records))
        return records

    def _parse_work(self, item: dict[str, Any], *, mode: str = "online") -> SourceRecord | None:
        title = clean_markup(item.get("title"))
        if not title:
            return None
        doi = normalize_doi(item.get("DOI"))
        authors = self._parse_authors(item.get("author"))
        abstract = clean_abstract(item.get("abstract"))
        online_date: date | None = None
        online_precision: str | None = None
        online_source: str | None = None
        if mode == "online":
            online_date, online_precision = parse_date_parts(item.get("published-online"))
            if online_date is not None:
                online_source = "crossref:published-online"
        else:
            created = item.get("created") or {}
            date_time = created.get("date-time") or ""
            if len(date_time) >= 10:
                try:
                    online_date = date.fromisoformat(date_time[:10])
                    online_precision = "approx"
                    online_source = "crossref:created"
                except ValueError:
                    online_date = None
            if online_date is None:
                online_date, online_precision = parse_date_parts(created.get("date-parts"))
                if online_date is not None:
                    online_precision = "approx"
                    online_source = "crossref:created"
        print_date, _ = parse_date_parts(item.get("published-print"))
        item_type = item.get("type")
        source_record_id = doi or item.get("URL") or f"titlehash:{normalize_title(title)[:80]}"
        return SourceRecord(
            source_name="crossref",
            source_record_id=str(source_record_id)[:255],
            title=title,
            authors=tuple(authors),
            doi=doi,
            abstract=abstract,
            online_date=online_date,
            online_date_source=online_source,
            online_date_precision=online_precision,
            print_date=print_date,
            volume=_opt_str(item.get("volume")),
            issue=_opt_str(item.get("issue")),
            pages=_opt_str(item.get("page")),
            url=f"https://doi.org/{doi}" if doi else item.get("URL"),
            item_type_raw=item_type,
            is_research=classify_research(item_type, title),
            language=item.get("language"),
            raw=item,
        )

    @staticmethod
    def _parse_authors(raw_authors: object) -> list[AuthorRecord]:
        result: list[AuthorRecord] = []
        if not isinstance(raw_authors, list):
            return result
        for raw in raw_authors:
            if not isinstance(raw, dict):
                continue
            given = clean_markup(raw.get("given")) or None
            family = clean_markup(raw.get("family")) or None
            name = clean_markup(raw.get("name")) or None
            display = " ".join(p for p in (given, family) if p) or name
            if not display:
                continue
            orcid = raw.get("ORCID")
            if orcid:
                orcid = str(orcid).replace("https://orcid.org/", "").replace("http://orcid.org/", "").strip()
            affiliations: list[str] = []
            for aff in raw.get("affiliation") or []:
                if isinstance(aff, dict):
                    aff_name = clean_markup(aff.get("name"))
                    if aff_name:
                        affiliations.append(aff_name)
            result.append(
                AuthorRecord(
                    display_name=display,
                    given_name=given,
                    family_name=family,
                    orcid=orcid,
                    affiliation_text="; ".join(affiliations) or None,
                )
            )
        return result


def _opt_str(value: object | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
