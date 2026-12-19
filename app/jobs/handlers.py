from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.ai.service import AIService
from app.catalog.models import JournalSyncState
from app.catalog.repository import list_journals
from app.core.config import Settings
from app.core.timeutil import local_today, to_local
from app.digest.service import DigestService
from app.ingestion.service import IngestionService
from app.jobs.errors import PermanentJobError
from app.jobs.queue import JobSnapshot
from app.topics.service import TopicService

logger = logging.getLogger(__name__)

ProgressCallback = Any


class JobHandlers:
    """Maps job types to application services. Contains orchestration only."""

    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        ingestion: IngestionService,
        *,
        topic_service: TopicService | None = None,
        ai_service: AIService | None = None,
        digest_service: DigestService | None = None,
    ):
        self.settings = settings
        self.session_factory = session_factory
        self.ingestion = ingestion
        self.topic_service = topic_service
        self.ai_service = ai_service
        self.digest_service = digest_service

    def mapping(self) -> dict[str, Any]:
        return {
            "backfill": self.handle_backfill,
            "daily_ingest": self.handle_daily_ingest,
            "quick_review": self.handle_quick_review,
            "deep_read": self.handle_deep_read,
            "weekly_digest": self.handle_weekly_digest,
        }

    async def handle_quick_review(self, job: JobSnapshot, progress: ProgressCallback) -> dict[str, Any]:
        if self.ai_service is None:
            raise PermanentJobError("AI service is not configured")
        paper_id = int(job.payload_json["paper_id"])
        progress({"phase": "reviewing", "paper_id": paper_id})
        return await self.ai_service.review_paper_quick(paper_id, job.payload_json.get("input_hash"))

    async def handle_deep_read(self, job: JobSnapshot, progress: ProgressCallback) -> dict[str, Any]:
        if self.ai_service is None:
            raise PermanentJobError("AI service is not configured")
        paper_id = int(job.payload_json["paper_id"])
        progress({"phase": "reading", "paper_id": paper_id})
        return await self.ai_service.review_deep_read(paper_id)

    async def handle_weekly_digest(self, job: JobSnapshot, progress: ProgressCallback) -> dict[str, Any]:
        if self.digest_service is None:
            raise PermanentJobError("Digest service is not configured")
        payload = job.payload_json
        week_start = date.fromisoformat(payload["week_start"])
        week_end = date.fromisoformat(payload["week_end"])
        progress({"phase": "building_digest", "week_start": week_start.isoformat(), "week_end": week_end.isoformat()})
        result = self.digest_service.run_digest(week_start, week_end)
        progress({"phase": "finished", "result": result})
        return result

    async def handle_backfill(self, job: JobSnapshot, progress: ProgressCallback) -> dict[str, Any]:
        payload = job.payload_json
        start_date = date.fromisoformat(payload["start_date"])
        end_date = date.fromisoformat(payload["end_date"])
        return await self._ingest_all(
            progress,
            fixed_window=(start_date, end_date),
            run_date=None,
        )

    async def handle_daily_ingest(self, job: JobSnapshot, progress: ProgressCallback) -> dict[str, Any]:
        run_date = date.fromisoformat(job.payload_json.get("run_date") or local_today(self.settings.timezone).isoformat())
        return await self._ingest_all(progress, fixed_window=None, run_date=run_date)

    def _window_for_journal(self, journal_id: int, run_date: date) -> tuple[date, date]:
        lookback = self.settings.incremental_lookback_days
        start = run_date - timedelta(days=lookback)
        with self.session_factory() as session:
            state = session.get(JournalSyncState, journal_id)
            if state is not None and state.last_success_at is not None:
                last_local = to_local(state.last_success_at, self.settings.timezone)
                if last_local is not None:
                    start = min(start, last_local.date() - timedelta(days=2))
        return start, run_date

    async def _ingest_all(
        self,
        progress: ProgressCallback,
        *,
        fixed_window: tuple[date, date] | None,
        run_date: date | None,
    ) -> dict[str, Any]:
        with self.session_factory() as session:
            journals = [(j.id, j.code, j.name) for j in list_journals(session, tracked_only=True)]
        total = len(journals)
        summary: dict[str, Any] = {
            "journals_total": total,
            "journals_succeeded": 0,
            "journals_failed": 0,
            "new_papers": 0,
            "existing_papers": 0,
            "fetched": 0,
            "enriched": 0,
            "errors": [],
            "journal_stats": [],
        }
        progress(
            {
                "phase": "starting",
                "index": 0,
                "total": total,
                "current_journal": None,
                "new_papers": 0,
                "journals_succeeded": 0,
                "journals_failed": 0,
            }
        )
        for index, (journal_id, code, name) in enumerate(journals, start=1):
            if fixed_window is not None:
                start_date, end_date = fixed_window
            else:
                assert run_date is not None
                start_date, end_date = self._window_for_journal(journal_id, run_date)
            progress(
                {
                    "phase": "ingesting",
                    "index": index,
                    "total": total,
                    "current_journal": code,
                    "current_journal_name": name,
                    "current_window": [start_date.isoformat(), end_date.isoformat()],
                    "new_papers": summary["new_papers"],
                    "journals_succeeded": summary["journals_succeeded"],
                    "journals_failed": summary["journals_failed"],
                }
            )
            try:
                stats = await self.ingestion.ingest_journal(journal_id, start_date, end_date)
            except Exception as exc:
                logger.exception("Journal %s failed", code)
                summary["journals_failed"] += 1
                summary["errors"].append({"journal": code, "error": f"{type(exc).__name__}: {exc}"[:1000]})
            else:
                summary["journals_succeeded"] += 1
                summary["new_papers"] += stats.new_papers
                summary["existing_papers"] += stats.existing_papers
                summary["fetched"] += stats.fetched
                summary["enriched"] += stats.enriched
                summary["journal_stats"].append(stats.as_dict())
                if stats.errors:
                    summary["errors"].append({"journal": code, "error": "; ".join(stats.errors)[:1000]})
        progress(
            {
                "phase": "finished",
                "index": total,
                "total": total,
                "current_journal": None,
                "new_papers": summary["new_papers"],
                "journals_succeeded": summary["journals_succeeded"],
                "journals_failed": summary["journals_failed"],
            }
        )
        # New papers may match existing topics. Rebuilding is idempotent and only
        # invalidates cached AI results when a paper's match set actually changes.
        if self.topic_service is not None:
            try:
                self.topic_service.rebuild_matches()
                if self.ai_service is not None:
                    summary["quick_enqueue"] = self.ai_service.enqueue_pending_quick_reviews()
            except Exception as exc:  # never fail a completed ingestion because of topic/AI bookkeeping
                logger.exception("Post-ingestion topic/AI bookkeeping failed")
                summary["errors"].append({"journal": "_post_ingest", "error": f"{type(exc).__name__}: {exc}"[:1000]})
        return summary
