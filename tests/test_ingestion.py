from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

from app.catalog.models import Journal, JournalSyncState
from app.catalog.repository import get_journal_by_code
from app.ingestion.service import IngestionService, JournalIngestStats
from app.jobs.handlers import JobHandlers
from app.jobs.queue import JobSnapshot
from app.papers.models import Paper, PaperAuthor, PaperSource
from app.sources.base import AuthorRecord, RSSOnlineItem, SourceError, SourceRecord


def _record(
    doi: str,
    title: str,
    *,
    abstract: str | None = None,
    online_date: date | None = date(2026, 12, 18),
    date_source: str | None = "crossref:published-online",
    date_precision: str | None = "day",
    is_research: bool = True,
    authors: tuple[AuthorRecord, ...] = (),
    source_record_id: str | None = None,
) -> SourceRecord:
    return SourceRecord(
        source_name="crossref",
        source_record_id=source_record_id or doi,
        title=title,
        authors=authors,
        doi=doi,
        abstract=abstract,
        online_date=online_date,
        online_date_source=date_source,
        online_date_precision=date_precision,
        url=f"https://doi.org/{doi}" if doi else None,
        item_type_raw="journal-article",
        is_research=is_research,
        raw={"DOI": doi, "title": [title]},
    )


class FakeCrossref:
    def __init__(self, records=None, *, error: Exception | None = None):
        self.records = list(records or [])
        self.error = error
        self.calls: list[dict] = []

    async def fetch(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return list(self.records)


class FakeRSS:
    def __init__(self, items=None):
        self.items = list(items or [])
        self.calls: list[str] = []

    async def fetch_available_online(self, url: str):
        self.calls.append(url)
        return list(self.items)


class FakeEnricher:
    def __init__(self, abstracts=None):
        self.abstracts = dict(abstracts or {})
        self.calls: list[list[str]] = []

    async def fetch_abstracts(self, dois):
        self.calls.append(list(dois))
        return {d: self.abstracts.get(d) for d in dois}


async def test_ingest_dedupes_enriches_and_records_provenance(runtime, settings):
    doi1 = "10.1287/mnsc.2099.00001"
    doi2 = "10.1287/mnsc.2099.00002"
    doi3 = "10.1287/mnsc.2099.00003"
    records = [
        _record(doi1, "Platform Design with Strategic Sellers", authors=(AuthorRecord(display_name="Alice Zhang", given_name="Alice", family_name="Zhang"), AuthorRecord(display_name="Bob Li"))),
        _record(doi2, "Dynamic Resource Allocation", abstract="A short original abstract.", online_date=date(2026, 12, 17)),
        _record(doi3, "Corrigendum to “Something”", is_research=False),
    ]
    enricher = FakeEnricher({doi1: "An abstract recovered from OpenAlex."})
    service = IngestionService(
        settings, runtime.session_factory,
        crossref=FakeCrossref(records), rss=FakeRSS(), enricher=enricher,
    )
    with runtime.session() as session:
        journal = get_journal_by_code(session, "mnsc")
        assert journal is not None
        journal_id = journal.id

    start, end = date(2026, 9, 20), date(2026, 12, 19)
    first = await service.ingest_journal(journal_id, start, end)
    assert first.fetched == 3
    assert first.new_papers == 3
    assert first.existing_papers == 0
    assert first.enriched == 1
    assert first.nonresearch == 1
    assert first.errors == []

    with runtime.session() as session:
        assert session.scalar(select(func.count(Paper.id))) == 3
        research_count = session.scalar(select(func.count(Paper.id)).where(Paper.is_research.is_(True)))
        assert research_count == 2
        paper = session.scalar(select(Paper).where(Paper.doi == doi1))
        assert paper is not None
        assert paper.has_abstract is True
        assert paper.abstract == "An abstract recovered from OpenAlex."
        assert paper.abstract_source == "openalex"
        assert paper.abstract_checked_at is not None
        assert paper.online_date == date(2026, 12, 18)
        assert paper.online_date_source == "crossref:published-online"
        assert paper.metadata_hash and len(paper.metadata_hash) == 64
        authors = list(session.scalars(select(PaperAuthor).where(PaperAuthor.paper_id == paper.id).order_by(PaperAuthor.position)).all())
        assert [a.display_name for a in authors] == ["Alice Zhang", "Bob Li"]
        assert session.scalar(select(func.count(PaperSource.id))) == 3
        state = session.get(JournalSyncState, journal_id)
        assert state is not None
        assert state.last_success_at is not None
        assert state.consecutive_failures == 0
        assert state.last_new_count == 3
        assert state.last_fetched_count == 3
        assert state.last_enriched_count == 1
    assert enricher.calls == [[doi1]]

    # Same data again: idempotent, no duplicate papers/sources, no repeat enrichment.
    second = await service.ingest_journal(journal_id, start, end)
    assert second.new_papers == 0
    assert second.existing_papers == 3
    assert second.enriched == 0
    with runtime.session() as session:
        assert session.scalar(select(func.count(Paper.id))) == 3
        assert session.scalar(select(func.count(PaperSource.id))) == 3
        paper = session.scalar(select(Paper).where(Paper.doi == doi1))
        assert paper is not None and paper.abstract == "An abstract recovered from OpenAlex."


async def test_rss_online_date_overrides_approximate_crossref_created_date(runtime, settings):
    doi = "10.1016/j.jacceco.2099.10001"
    title = "Costly Dissent and Information Transmission"
    created = _record(
        doi, title, online_date=date(2026, 12, 10),
        date_source="crossref:created", date_precision="approx",
    )
    fake_crossref = FakeCrossref([created])
    fake_rss = FakeRSS(
        [RSSOnlineItem(title=title, online_date=date(2026, 12, 17), url="https://www.sciencedirect.com/science/article/pii/X")]
    )
    service = IngestionService(
        settings, runtime.session_factory,
        crossref=fake_crossref, rss=fake_rss, enricher=FakeEnricher(),
    )
    with runtime.session() as session:
        journal = get_journal_by_code(session, "jae")
        assert journal is not None
        journal_id, rss_url = journal.id, journal.rss_url
    stats = await service.ingest_journal(journal_id, date(2026, 9, 20), date(2026, 12, 19))
    assert stats.fetched == 1 and stats.new_papers == 1
    assert fake_crossref.calls[0]["mode"] == "created"
    assert fake_rss.calls == [rss_url]
    with runtime.session() as session:
        paper = session.scalar(select(Paper).where(Paper.doi == doi))
        assert paper is not None
        assert paper.online_date == date(2026, 12, 17)
        assert paper.online_date_source == "sciencedirect:rss"
        assert paper.online_date_precision == "day"


async def test_journal_failure_is_recorded_and_success_resets_state(runtime, settings):
    with runtime.session() as session:
        journal = get_journal_by_code(session, "opre")
        assert journal is not None
        journal_id = journal.id
    broken = IngestionService(
        settings, runtime.session_factory,
        crossref=FakeCrossref(error=SourceError("upstream unavailable")),
        rss=FakeRSS(), enricher=FakeEnricher(),
    )
    with pytest.raises(SourceError):
        await broken.ingest_journal(journal_id, date(2026, 12, 1), date(2026, 12, 19))
    with runtime.session() as session:
        state = session.get(JournalSyncState, journal_id)
        assert state is not None
        assert state.consecutive_failures == 1
        assert "upstream unavailable" in (state.last_error or "")
        assert state.last_success_at is None

    healthy = IngestionService(
        settings, runtime.session_factory,
        crossref=FakeCrossref([_record("10.1287/opre.2099.0001", "A Recovery Paper")]),
        rss=FakeRSS(), enricher=FakeEnricher(),
    )
    await healthy.ingest_journal(journal_id, date(2026, 12, 1), date(2026, 12, 19))
    with runtime.session() as session:
        state = session.get(JournalSyncState, journal_id)
        assert state is not None
        assert state.consecutive_failures == 0
        assert state.last_error is None
        assert state.last_success_at is not None


class FlakyIngestion:
    def __init__(self, session_factory, failing_code: str = "amj"):
        self.session_factory = session_factory
        self.failing_code = failing_code
        self.calls: list[str] = []

    async def ingest_journal(self, journal_id: int, start_date, end_date) -> JournalIngestStats:
        with self.session_factory() as session:
            journal = session.get(Journal, journal_id)
            assert journal is not None
            code = journal.code
        self.calls.append(code)
        if code == self.failing_code:
            raise SourceError("simulated single-journal outage")
        return JournalIngestStats(journal_code=code, fetched=1, new_papers=1, online_dated=1)


async def test_handler_isolates_single_journal_failure(runtime, settings):
    flaky = FlakyIngestion(runtime.session_factory)
    handlers = JobHandlers(settings, runtime.session_factory, flaky)  # type: ignore[arg-type]
    job = JobSnapshot(
        id=1, type="backfill", payload_json={"start_date": "2026-09-20", "end_date": "2026-12-19"},
        idempotency_key="k", priority=0, attempts=1, max_attempts=3,
    )
    updates: list[dict] = []
    summary = await handlers.handle_backfill(job, updates.append)
    assert len(flaky.calls) == 24
    assert summary["journals_total"] == 24
    assert summary["journals_succeeded"] == 23
    assert summary["journals_failed"] == 1
    assert summary["new_papers"] == 23
    assert summary["errors"][0]["journal"] == "amj"
    assert any(u.get("phase") == "finished" for u in updates)
