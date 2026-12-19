from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.config import Settings
from app.core.timeutil import local_today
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
        trigger = CronTrigger(
            hour=self.settings.daily_ingest_hour,
            minute=self.settings.daily_ingest_minute,
            timezone=tz,
        )
        scheduler.add_job(
            self._enqueue_daily,
            trigger,
            id="daily_ingest",
            name="Daily UTD24 ingestion",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        scheduler.start()
        self.scheduler = scheduler
        logger.info(
            "Scheduler started; daily ingestion at %02d:%02d %s",
            self.settings.daily_ingest_hour,
            self.settings.daily_ingest_minute,
            self.settings.timezone,
        )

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

    def shutdown(self) -> None:
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
