from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.catalog.models import Journal, JournalSyncState
from app.core.config import PROJECT_ROOT

DEFAULT_CATALOG_PATH = PROJECT_ROOT / "config" / "journals.yaml"


class JournalSeed(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    code: str = Field(min_length=2, max_length=32)
    name: str
    short_name: str
    field: str
    publisher: str
    issn_print: str | None = None
    issn_electronic: str | None = None
    crossref_issn: str = Field(min_length=4, max_length=16)
    discovery_source: str = "crossref"
    rss_url: str | None = None


class CatalogSeed(BaseModel):
    version: str
    source: str
    checked_at: str
    journals: list[JournalSeed]


@lru_cache(maxsize=4)
def load_catalog(path: str = str(DEFAULT_CATALOG_PATH)) -> CatalogSeed:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    catalog = CatalogSeed.model_validate(raw)
    return catalog


def sync_catalog(session: Session, catalog: CatalogSeed | None = None) -> int:
    """Idempotently upsert the journal catalog.

    Existing ``is_tracked`` choices are preserved; new journals default to
    tracked. Also ensures each journal has a sync-state row.
    """
    catalog = catalog or load_catalog()
    existing = {j.code: j for j in session.scalars(select(Journal)).all()}
    for order, seed in enumerate(catalog.journals):
        journal = existing.get(seed.code)
        if journal is None:
            journal = Journal(
                code=seed.code,
                name=seed.name,
                short_name=seed.short_name,
                field=seed.field,
                publisher=seed.publisher,
                issn_print=seed.issn_print,
                issn_electronic=seed.issn_electronic,
                crossref_issn=seed.crossref_issn,
                discovery_source=seed.discovery_source,
                rss_url=seed.rss_url,
                is_tracked=True,
                sort_order=order,
                catalog_version=catalog.version,
            )
            session.add(journal)
            session.flush()
            existing[seed.code] = journal
        else:
            journal.name = seed.name
            journal.short_name = seed.short_name
            journal.field = seed.field
            journal.publisher = seed.publisher
            journal.issn_print = seed.issn_print
            journal.issn_electronic = seed.issn_electronic
            journal.crossref_issn = seed.crossref_issn
            journal.discovery_source = seed.discovery_source
            journal.rss_url = seed.rss_url
            journal.sort_order = order
            journal.catalog_version = catalog.version
        if journal.sync_state is None:
            state = session.get(JournalSyncState, journal.id)
            if state is None:
                session.add(JournalSyncState(journal_id=journal.id))
    session.commit()
    return len(catalog.journals)


def list_journals(session: Session, *, tracked_only: bool = False) -> list[Journal]:
    stmt = select(Journal)
    if tracked_only:
        stmt = stmt.where(Journal.is_tracked.is_(True))
    stmt = stmt.order_by(Journal.sort_order, Journal.id)
    return list(session.scalars(stmt).all())


def get_journal_by_code(session: Session, code: str) -> Journal | None:
    return session.scalar(select(Journal).where(Journal.code == code))
