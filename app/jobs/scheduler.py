from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.config import Settings
from app.core.timeutil import local_today
from app.digest.service import latest_completed_week
from app.jobs.queue import JobQueue

logger = logging.getLogger(__name__)


class AppScheduler:
    """Thin scheduler wrapper: cron fires enqueue durable jobs only."""

    def __init__(self, settings: Settings, queue: JobQueue):
        self.settings = settings
        self.queue = queue
        self.scheduler: AsyncIOScheduler | None = None

    def start(self) -> None:
        tz = ZoneInfo(self.settings.timezone)
        scheduler = AsyncIOScheduler(timezone=tz)
        self._configure_jobs(scheduler)
        scheduler.start()
        self.scheduler = scheduler
        logger.info(
            "Scheduler started; daily ingestion at %02d:%02d %s; weekly digest %s %02d:%02d",
            self.settings.daily_ingest_hour,
            self.settings.daily_ingest_minute,
            self.settings.timezone,
            self.settings.weekly_digest_day,
            self.settings.weekly_digest_hour,
            self.settings.weekly_digest_minute,
        )

    def _configure_jobs(self, scheduler: AsyncIOScheduler) -> None:
        tz = ZoneInfo(self.settings.timezone)
        scheduler.add_job(
            self._enqueue_daily,
            CronTrigger(hour=self.settings.daily_ingest_hour, minute=self.settings.daily_ingest_minute, timezone=tz),
            id="daily_ingest",
            name="Daily UTD24 ingestion",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        scheduler.add_job(
            self._enqueue_weekly_digest,
            CronTrigger(
                day_of_week=self.settings.weekly_digest_day,
                hour=self.settings.weekly_digest_hour,
                minute=self.settings.weekly_digest_minute,
                timezone=tz,
            ),
            id="weekly_digest",
            name="Weekly topic digest",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )

    def refresh(self) -> None:
        """Re-apply schedule settings changed from the settings page."""
        if self.scheduler is not None and self.scheduler.running:
            self._configure_jobs(self.scheduler)
            logger.info("Scheduler jobs refreshed from settings")

    async def _enqueue_daily(self) -> None:
        run_date = local_today(self.settings.timezone)
        key = f"daily:{run_date.isoformat()}"
        job, created = self.queue.enqueue(
            "daily_ingest",
            {"run_date": run_date.isoformat()},
            idempotency_key=key,
            priority=10,
        )
        logger.info("Scheduled daily ingest %s -> job #%s created=%s", run_date, job.id, created)

    async def _enqueue_weekly_digest(self) -> None:
        run_date = local_today(self.settings.timezone)
        week_start, week_end = latest_completed_week(run_date)
        if not self.settings.digest_enabled:
            logger.info("Weekly digest disabled in settings; not enqueued")
            return
        key = f"weekly_digest:{week_start.isoformat()}"
        job, created = self.queue.enqueue(
            "weekly_digest",
            {"week_start": week_start.isoformat(), "week_end": week_end.isoformat()},
            idempotency_key=key,
            priority=15,
            max_attempts=2,
        )
        logger.info("Scheduled weekly digest week=%s -> job #%s created=%s", week_start, job.id, created)

    def shutdown(self) -> None:
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
