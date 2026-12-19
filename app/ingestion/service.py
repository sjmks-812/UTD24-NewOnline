from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.catalog.models import Journal, JournalSyncState
from app.core.config import Settings
from app.core.timeutil import utcnow
from app.ingestion.normalize import (
    make_dedupe_key,
    metadata_hash,
    normalize_doi,
    normalize_title,
)
from app.papers.models import Paper, PaperAuthor, PaperSource
from app.sources.base import AuthorRecord, SourceError, SourceRecord
from app.sources.crossref import CrossrefSource
from app.sources.openalex import OpenAlexEnricher
from app.sources.rss import ScienceDirectRSS

logger = logging.getLogger(__name__)

_DATE_SOURCE_PRIORITY: dict[str, int] = {
    "sciencedirect:rss": 30,
    "crossref:published-online": 20,
    "crossref:created": 10,
}


@dataclass(frozen=True)
class JournalSnapshot:
    id: int
    code: str
    name: str
    crossref_issn: str
    discovery_source: str
    rss_url: str | None


@dataclass
class JournalIngestStats:
    journal_code: str
    fetched: int = 0
    new_papers: int = 0
    existing_papers: int = 0
    nonresearch: int = 0
    online_dated: int = 0
    enriched: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class IngestionService:
    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        crossref: CrossrefSource | Any | None = None,
        rss: ScienceDirectRSS | Any | None = None,
        enricher: OpenAlexEnricher | Any | None = None,
    ):
        self.settings = settings
        self.session_factory = session_factory
        self.crossref = crossref or CrossrefSource(settings)
        self.rss = rss or ScienceDirectRSS(settings)
        self.enricher = enricher or OpenAlexEnricher(settings)

    # ------------------------------------------------------------------ public
    async def ingest_journal(
        self, journal_id: int, start_date: date, end_date: date
    ) -> JournalIngestStats:
        """Fetch, normalize and upsert one journal. Isolated from other journals."""
        snapshot = self._get_snapshot(journal_id)
        if snapshot is None:
            raise ValueError(f"journal not found: {journal_id}")
        self._mark_attempt(journal_id)
        stats = JournalIngestStats(journal_code=snapshot.code)
        try:
            records = await self._discover(snapshot, start_date, end_date, stats)
            stats.fetched = len(records)
            now = utcnow()
            for record in records:
                try:
                    # One short transaction per record so one malformed item can
                    # never roll back or lose the rest of the batch.
                    with self.session_factory() as session:
                        journal = session.get(Journal, journal_id)
                        if journal is None:
                            raise ValueError(f"journal not found: {journal_id}")
                        _, is_new = self._upsert_record(session, journal, record, now)
                        session.commit()
                except Exception as exc:
                    logger.exception("Failed to upsert record %s", record.source_record_id)
                    stats.errors.append(f"{record.source_record_id}: {exc}")
                    continue
                if is_new:
                    stats.new_papers += 1
                else:
                    stats.existing_papers += 1
                if record.online_date is not None:
                    stats.online_dated += 1
                if not record.is_research:
                    stats.nonresearch += 1
        except Exception as exc:
            self._mark_failure(journal_id, exc)
            raise

        enriched = 0
        try:
            enriched = await self.enrich_missing_abstracts(journal_id=journal_id)
        except Exception as exc:  # enrichment is best-effort; never fails ingestion
            logger.warning("Abstract enrichment failed for %s: %s", snapshot.code, exc)
            stats.warnings.append(f"abstract enrichment: {exc}")
        stats.enriched = enriched
        self._mark_success(journal_id, stats)
        return stats

    async def enrich_missing_abstracts(
        self, *, journal_id: int | None = None, limit: int = 400
    ) -> int:
        """Best-effort abstract enrichment via OpenAlex for DOI-bearing papers."""
        with self.session_factory() as session:
            stmt = (
                select(Paper.id, Paper.doi)
                .where(
                    Paper.has_abstract.is_(False),
                    Paper.abstract_checked_at.is_(None),
                    Paper.doi.is_not(None),
                    Paper.is_research.is_(True),
                )
                .limit(limit)
            )
            if journal_id is not None:
                stmt = stmt.where(Paper.journal_id == journal_id)
            rows = list(session.execute(stmt).all())
        if not rows:
            return 0
        ids = [row[0] for row in rows]
        dois = [row[1] for row in rows if row[1]]
        abstracts = await self.enricher.fetch_abstracts(dois)
        now = utcnow()
        updated = 0
        with self.session_factory() as session:
            for paper_id in ids:
                paper = session.get(Paper, paper_id)
                if paper is None:
                    continue
                paper.abstract_checked_at = now
                abstract = abstracts.get(paper.doi or "")
                if abstract and not paper.has_abstract:
                    paper.abstract = abstract
                    paper.abstract_source = "openalex"
                    paper.has_abstract = True
                    paper.metadata_hash = metadata_hash(
                        paper.title, paper.abstract, [a.display_name for a in paper.authors]
                    )
                    paper.updated_at = now
                    updated += 1
                else:
                    paper.updated_at = now
            session.commit()
        logger.info("Abstract enrichment checked=%d updated=%d", len(ids), updated)
        return updated

    # ---------------------------------------------------------------- internals
    def _get_snapshot(self, journal_id: int) -> JournalSnapshot | None:
        with self.session_factory() as session:
            journal = session.get(Journal, journal_id)
            if journal is None:
                return None
            return JournalSnapshot(
                id=journal.id,
                code=journal.code,
                name=journal.name,
                crossref_issn=journal.crossref_issn,
                discovery_source=journal.discovery_source,
                rss_url=journal.rss_url,
            )

    async def _discover(
        self,
        snapshot: JournalSnapshot,
        start_date: date,
        end_date: date,
        stats: JournalIngestStats,
    ) -> list[SourceRecord]:
        if snapshot.discovery_source == "crossref":
            return await self.crossref.fetch(
                issn=snapshot.crossref_issn,
                start_date=start_date,
                end_date=end_date,
                mode="online",
            )
        if snapshot.discovery_source == "crossref_created":
            records = await self.crossref.fetch(
                issn=snapshot.crossref_issn,
                start_date=start_date,
                end_date=end_date,
                mode="created",
            )
            if snapshot.rss_url:
                try:
                    rss_items = await self.rss.fetch_available_online(snapshot.rss_url)
                except Exception as exc:
                    logger.warning("RSS date override failed for %s: %s", snapshot.code, exc)
                    stats.warnings.append(f"rss: {exc}")
                    return records
                by_title = {normalize_title(item.title): item for item in rss_items}
                matched = 0
                for idx, record in enumerate(records):
                    item = by_title.get(normalize_title(record.title))
                    if item is not None:
                        records[idx] = dataclasses.replace(
                            record,
                            online_date=item.online_date,
                            online_date_source="sciencedirect:rss",
                            online_date_precision="day",
                        )
                        matched += 1
                logger.info(
                    "RSS override for %s: %d items, matched %d crossref records",
                    snapshot.code, len(rss_items), matched,
                )
            return records
        raise SourceError(f"Unknown discovery source: {snapshot.discovery_source}")

    def _upsert_record(
        self, session: Session, journal: Journal, record: SourceRecord, now: Any
    ) -> tuple[Paper, bool]:
        doi = normalize_doi(record.doi)
        dedupe_key = make_dedupe_key(doi=doi, journal_code=journal.code, title=record.title)
        paper = session.scalar(select(Paper).where(Paper.dedupe_key == dedupe_key))
        is_new = paper is None
        if paper is None:
            paper = Paper(
                dedupe_key=dedupe_key,
                doi=doi,
                journal_id=journal.id,
                title=record.title,
                abstract=record.abstract,
                abstract_source=record.source_name if record.abstract else None,
                has_abstract=bool(record.abstract),
                item_type_raw=record.item_type_raw,
                is_research=record.is_research,
                online_date=record.online_date,
                online_date_source=record.online_date_source,
                online_date_precision=record.online_date_precision,
                print_date=record.print_date,
                volume=record.volume,
                issue=record.issue,
                pages=record.pages,
                url=record.url,
                language=record.language,
                first_seen_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(paper)
            session.flush()
            self._set_authors(paper, record.authors)
        else:
            self._merge_into_existing(paper, record, now)
            if not paper.authors and record.authors:
                self._set_authors(paper, record.authors)
        session.flush()
        self._record_source(session, paper, record, now)
        paper.metadata_hash = metadata_hash(
            paper.title, paper.abstract, [a.display_name for a in paper.authors]
        )
        return paper, is_new

    def _merge_into_existing(self, paper: Paper, record: SourceRecord, now: Any) -> None:
        incoming_doi = normalize_doi(record.doi)
        if paper.doi is None and incoming_doi:
            paper.doi = incoming_doi
        if record.title and len(record.title) > len(paper.title or ""):
            paper.title = record.title
        if record.abstract and (
            not paper.abstract or len(record.abstract) > len(paper.abstract)
        ):
            paper.abstract = record.abstract
            paper.abstract_source = record.source_name
            paper.has_abstract = True
        existing_priority = _DATE_SOURCE_PRIORITY.get(paper.online_date_source or "", 0)
        incoming_priority = _DATE_SOURCE_PRIORITY.get(record.online_date_source or "", 0)
        if record.online_date is not None and (
            paper.online_date is None or incoming_priority > existing_priority
        ):
            paper.online_date = record.online_date
            paper.online_date_source = record.online_date_source
            paper.online_date_precision = record.online_date_precision
        for attr in ("print_date", "volume", "issue", "pages", "url", "language", "item_type_raw"):
            incoming = getattr(record, attr)
            if incoming is not None:
                setattr(paper, attr, incoming)
        paper.is_research = record.is_research
        paper.updated_at = now

    @staticmethod
    def _set_authors(paper: Paper, authors: tuple[AuthorRecord, ...]) -> None:
        paper.authors.clear()
        for position, author in enumerate(authors):
            paper.authors.append(
                PaperAuthor(
                    position=position,
                    display_name=author.display_name or "Unknown",
                    given_name=author.given_name,
                    family_name=author.family_name,
                    orcid=author.orcid,
                    affiliation_text=author.affiliation_text,
                )
            )

    @staticmethod
    def _record_source(session: Session, paper: Paper, record: SourceRecord, now: Any) -> None:
        existing = session.scalar(
            select(PaperSource).where(
                PaperSource.paper_id == paper.id,
                PaperSource.source_name == record.source_name,
                PaperSource.source_record_id == record.source_record_id,
            )
        )
        if existing is None:
            session.add(
                PaperSource(
                    paper_id=paper.id,
                    source_name=record.source_name,
                    source_record_id=record.source_record_id,
                    source_url=record.url,
                    raw_json=record.raw,
                    fetched_at=now,
                    first_seen_at=now,
                )
            )

    def _mark_attempt(self, journal_id: int) -> None:
        with self.session_factory() as session:
            state = session.get(JournalSyncState, journal_id)
            if state is None:
                state = JournalSyncState(journal_id=journal_id)
                session.add(state)
            state.last_attempt_at = utcnow()
            session.commit()

    def _mark_failure(self, journal_id: int, exc: Exception) -> None:
        with self.session_factory() as session:
            state = session.get(JournalSyncState, journal_id)
            if state is None:
                state = JournalSyncState(journal_id=journal_id)
                session.add(state)
            state.last_attempt_at = utcnow()
            state.last_error = f"{type(exc).__name__}: {exc}"[:2000]
            state.consecutive_failures = (state.consecutive_failures or 0) + 1
            session.commit()

    def _mark_success(self, journal_id: int, stats: JournalIngestStats) -> None:
        with self.session_factory() as session:
            state = session.get(JournalSyncState, journal_id)
            if state is None:
                state = JournalSyncState(journal_id=journal_id)
                session.add(state)
            now = utcnow()
            state.last_success_at = now
            state.last_error = None
            state.consecutive_failures = 0
            state.last_new_count = stats.new_papers
            state.last_fetched_count = stats.fetched
            state.last_enriched_count = stats.enriched
            session.commit()

    def count_papers(self, *, research_only: bool = True) -> int:
        with self.session_factory() as session:
            stmt = select(func.count(Paper.id))
            if research_only:
                stmt = stmt.where(Paper.is_research.is_(True))
            return int(session.scalar(stmt) or 0)
