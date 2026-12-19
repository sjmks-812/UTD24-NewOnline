from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.timeutil import utcnow
from app.jobs.models import Job

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobSnapshot:
    id: int
    type: str
    payload_json: dict[str, Any]
    idempotency_key: str
    priority: int
    attempts: int
    max_attempts: int


class JobQueue:
    """Small durable job queue stored in the same SQLite database."""

    def __init__(self, session_factory: sessionmaker[Session]):
        self.session_factory = session_factory

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str,
        priority: int = 0,
        max_attempts: int = 3,
        available_at: datetime | None = None,
    ) -> tuple[Job, bool]:
        now = utcnow()
        with self.session_factory() as session:
            existing = session.scalar(
                select(Job).where(Job.idempotency_key == idempotency_key)
            )
            if existing is not None:
                return existing, False
            job = Job(
                type=job_type,
                payload_json=payload,
                idempotency_key=idempotency_key,
                priority=priority,
                status="queued",
                attempts=0,
                max_attempts=max_attempts,
                available_at=available_at or now,
                created_at=now,
            )
            session.add(job)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.scalar(
                    select(Job).where(Job.idempotency_key == idempotency_key)
                )
                if existing is None:
                    raise
                return existing, False
            logger.info("Enqueued job #%s %s (%s)", job.id, job.type, job.idempotency_key)
            return job, True

    def get_by_key(self, idempotency_key: str) -> Job | None:
        with self.session_factory() as session:
            return session.scalar(
                select(Job).where(Job.idempotency_key == idempotency_key)
            )

    def get(self, job_id: int) -> Job | None:
        with self.session_factory() as session:
            return session.get(Job, job_id)

    def claim_next(self) -> JobSnapshot | None:
        now = utcnow()
        with self.session_factory() as session:
            job = session.scalar(
                select(Job)
                .where(Job.status == "queued", Job.available_at <= now)
                .order_by(Job.priority.desc(), Job.id.asc())
                .limit(1)
            )
            if job is None:
                return None
            job.status = "running"
            job.attempts = (job.attempts or 0) + 1
            job.started_at = now
            job.lease_until = now + timedelta(minutes=60)
            job.last_error = None
            session.commit()
            return JobSnapshot(
                id=job.id,
                type=job.type,
                payload_json=dict(job.payload_json or {}),
                idempotency_key=job.idempotency_key,
                priority=job.priority,
                attempts=job.attempts,
                max_attempts=job.max_attempts,
            )

    def update_progress(self, job_id: int, update: dict[str, Any]) -> None:
        with self.session_factory() as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            merged = dict(job.progress_json or {})
            merged.update(update)
            job.progress_json = merged
            session.commit()

    def succeed(self, job_id: int, result: dict[str, Any] | None = None) -> None:
        with self.session_factory() as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            job.status = "succeeded"
            job.finished_at = utcnow()
            job.lease_until = None
            job.result_json = result or {}
            session.commit()
            logger.info("Job #%s %s succeeded", job.id, job.type)

    def fail(self, job_id: int, error: str, *, retryable: bool = True) -> None:
        now = utcnow()
        with self.session_factory() as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            job.last_error = error[:4000]
            job.lease_until = None
            if retryable and job.attempts < job.max_attempts:
                delay = min(2 ** max(job.attempts, 1), 300)
                job.status = "queued"
                job.available_at = now + timedelta(seconds=delay)
                job.finished_at = None
                logger.warning(
                    "Job #%s %s failed (attempt %s/%s), retrying in %ss: %s",
                    job.id, job.type, job.attempts, job.max_attempts, delay, error[:300],
                )
            else:
                job.status = "failed"
                job.finished_at = now
                logger.error("Job #%s %s permanently failed: %s", job.id, job.type, error[:500])
            session.commit()

    def defer(self, job_id: int, *, retry_at: datetime, note: str) -> None:
        """Release a running job back to the queue without burning an attempt."""
        with self.session_factory() as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            job.status = "queued"
            job.available_at = retry_at
            job.lease_until = None
            job.attempts = max((job.attempts or 1) - 1, 0)
            job.last_error = note[:4000]
            session.commit()
            logger.info("Job #%s %s deferred until %s: %s", job.id, job.type, retry_at, note[:200])

    def recover_orphaned_jobs(self) -> int:
        """Called once at startup: jobs left 'running' belong to a dead process."""
        recovered = 0
        now = utcnow()
        with self.session_factory() as session:
            jobs = list(session.scalars(select(Job).where(Job.status == "running")).all())
            for job in jobs:
                job.lease_until = None
                if job.attempts < job.max_attempts:
                    job.status = "queued"
                    job.available_at = now
                else:
                    job.status = "failed"
                    job.finished_at = now
                recovered += 1
            session.commit()
        return recovered
