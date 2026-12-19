from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any


class SourceError(RuntimeError):
    """Raised when an external metadata source cannot be read."""


@dataclass(frozen=True)
class AuthorRecord:
    display_name: str
    given_name: str | None = None
    family_name: str | None = None
    orcid: str | None = None
    affiliation_text: str | None = None


@dataclass(frozen=True)
class SourceRecord:
    """Normalized metadata for one record from one source."""

    source_name: str
    source_record_id: str
    title: str
    authors: tuple[AuthorRecord, ...] = ()
    doi: str | None = None
    abstract: str | None = None
    online_date: date | None = None
    online_date_source: str | None = None
    online_date_precision: str | None = None
    print_date: date | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    url: str | None = None
    item_type_raw: str | None = None
    is_research: bool = True
    language: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RSSOnlineItem:
    title: str
    online_date: date
    url: str | None = None
    authors: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)
