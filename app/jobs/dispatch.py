from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.timeutil import local_now, local_today
from app.digest.models import Digest
from app.digest.service import latest_completed_week
from app.jobs.queue import JobQueue
from app.papers.models import Paper

logger = logging.getLogger(__name__)


def enqueue_backfill(
    settings: Settings,
    queue: JobQueue,
    *,
    days: int | None = None,
    force: bool = False,
    end_date: date | None = None,
) -> tuple[Any, bool]:
    end = end_date or local_today(settings.timezone)
    start = end - timedelta(days=days or settings.backfill_days)
    key = f"backfill:{start.isoformat()}:{end.isoformat()}"
    if force:
        key = f"{key}:force:{local_now(settings.timezone).strftime('%Y%m%d%H%M%S')}"
    return queue.enqueue(
        "backfill",
        {"start_date": start.isoformat(), "end_date": end.isoformat()},
        idempotency_key=key,
        priority=20,
        max_attempts=3,
    )


def enqueue_immediate_daily(settings: Settings, queue: JobQueue) -> tuple[Any, bool]:
    now = local_now(settings.timezone)
    run_date = now.date()
    key = f"manual_daily:{run_date.isoformat()}:{now.strftime('%H%M%S')}"
    return queue.enqueue(
        "daily_ingest",
        {"run_date": run_date.isoformat()},
        idempotency_key=key,
        priority=30,
        max_attempts=3,
    )


def enqueue_weekly_digest(
    settings: Settings,
    queue: JobQueue,
    *,
    week_start: date | None = None,
    week_end: date | None = None,
    force: bool = False,
) -> tuple[Any, bool]:
    if week_start is None or week_end is None:
        week_start, week_end = latest_completed_week(local_today(settings.timezone))
    key = f"weekly_digest:{week_start.isoformat()}"
    if force:
        key = f"{key}:force:{local_now(settings.timezone).strftime('%Y%m%d%H%M%S')}"
    return queue.enqueue(
        "weekly_digest",
        {"week_start": week_start.isoformat(), "week_end": week_end.isoformat()},
        idempotency_key=key,
        priority=15,
        max_attempts=2,
    )


def ensure_weekly_digest_catchup(
    settings: Settings, queue: JobQueue, session_factory: sessionmaker[Session]
) -> list[dict[str, Any]]:
    """On startup, queue the most recent completed week if it was never generated."""
    if not settings.digest_enabled:
        return []
    week_start, week_end = latest_completed_week(local_today(settings.timezone))
    with session_factory() as session:
        if session.scalar(select(Digest.id).where(Digest.week_start == week_start)) is not None:
            return []
    job, created = enqueue_weekly_digest(settings, queue, week_start=week_start, week_end=week_end)
    if created:
        logger.info("Startup: queued weekly digest for %s..%s job #%s", week_start, week_end, job.id)
        return [{"action": "weekly_digest_catchup", "job_id": job.id, "created": True}]
    return []


def ensure_startup_jobs(
    settings: Settings, queue: JobQueue, session_factory: sessionmaker[Session]
) -> list[dict[str, Any]]:
    """Queue first-run backfill or a missed daily catch-up if needed."""
    actions: list[dict[str, Any]] = []
    with session_factory() as session:
        paper_count = int(session.scalar(select(func.count(Paper.id))) or 0)
    if paper_count == 0 and settings.auto_backfill_on_empty:
        job, created = enqueue_backfill(settings, queue)
        if created:
            actions.append({"action": "auto_backfill", "job_id": job.id, "created": True})
            logger.info("Startup: empty database, backfill job #%s created", job.id)
        return actions
    if paper_count > 0 and settings.auto_daily_catchup:
        now = local_now(settings.timezone)
        scheduled_today = now.replace(
            hour=settings.daily_ingest_hour,
            minute=settings.daily_ingest_minute,
            second=0,
            microsecond=0,
        )
        target = now.date() if now >= scheduled_today else (now.date() - timedelta(days=1))
        key = f"daily:{target.isoformat()}"
        if queue.get_by_key(key) is None:
            job, created = queue.enqueue(
                "daily_ingest",
                {"run_date": target.isoformat()},
                idempotency_key=key,
                priority=10,
            )
            if created:
                actions.append({"action": "daily_catchup", "job_id": job.id, "created": True})
                logger.info("Startup: missed daily %s, job #%s created", target, job.id)
    return actions
