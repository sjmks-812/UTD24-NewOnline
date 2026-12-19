from __future__ import annotations

from sqlalchemy import select

from app.catalog.models import Journal, JournalSyncState
from app.catalog.repository import load_catalog, sync_catalog


def test_catalog_contains_24_current_utd24_journals():
    catalog = load_catalog()
    assert catalog.version == "2026-12-19"
    assert len(catalog.journals) == 24
    assert len({j.code for j in catalog.journals}) == 24
    codes = {j.code for j in catalog.journals}
    assert {"jom", "ijoc", "mnsc", "msom", "isr", "jibs"} <= codes
    # Current official list does not contain Contemporary Accounting Research.
    assert "car" not in codes and "con" not in codes
    for journal in catalog.journals:
        assert journal.crossref_issn
        assert journal.discovery_source in {"crossref", "crossref_created"}
    jfe = next(j for j in catalog.journals if j.code == "jfe")
    assert jfe.discovery_source == "crossref_created" and jfe.rss_url


def test_sync_catalog_is_idempotent_and_preserves_tracked_choice(runtime):
    factory = runtime.session_factory
    with factory() as session:
        journals = list(session.scalars(select(Journal)).all())
        assert len(journals) == 24
        journal = next(j for j in journals if j.code == "amj")
        journal.is_tracked = False
        session.commit()
        journal_id = journal.id
    with factory() as session:
        assert sync_catalog(session) == 24
        assert sync_catalog(session) == 24
        again = session.get(Journal, journal_id)
        assert again is not None and again.is_tracked is False
        states = list(session.scalars(select(JournalSyncState)).all())
        assert len(states) == 24
