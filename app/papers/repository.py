from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.catalog.models import Journal, JournalSyncState
from app.jobs.models import Job
from app.papers.models import Paper


@dataclass
class FeedStats:
    total_research: int
    today_new: int
    last_seven_days: int
    pending_abstract: int
    tracked_journals: int
    journals_with_errors: int
    latest_online_date: date | None
    latest_success_at: object | None


def _base_conditions(
    *,
    journal_code: str | None,
    days: int | None,
    today: date,
    include_non_research: bool,
) -> list:
    conditions = []
    if not include_non_research:
        conditions.append(Paper.is_research.is_(True))
    if journal_code:
        conditions.append(Journal.code == journal_code)
    if days and days > 0:
        conditions.append(Paper.online_date >= today - timedelta(days=days - 1))
    return conditions


def list_papers(
    session: Session,
    *,
    journal_code: str | None = None,
    days: int | None = None,
    today: date,
    include_non_research: bool = False,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[Paper], int]:
    page = max(page, 1)
    conditions = _base_conditions(
        journal_code=journal_code, days=days, today=today,
        include_non_research=include_non_research,
    )
    total_stmt = (
        select(func.count(Paper.id))
        .select_from(Paper)
        .join(Journal, Paper.journal_id == Journal.id)
        .where(*conditions)
    )
    total = int(session.scalar(total_stmt) or 0)
    stmt = (
        select(Paper)
        .join(Journal, Paper.journal_id == Journal.id)
        .where(*conditions)
        .options(selectinload(Paper.journal), selectinload(Paper.authors))
        .order_by(
            Paper.online_date.is_(None).asc(),
            Paper.online_date.desc(),
            Paper.first_seen_at.desc(),
            Paper.id.desc(),
        )
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    items = list(session.scalars(stmt).all())
    return items, total


def get_paper(session: Session, paper_id: int) -> Paper | None:
    stmt = (
        select(Paper)
        .where(Paper.id == paper_id)
        .options(
            selectinload(Paper.journal),
            selectinload(Paper.authors),
            selectinload(Paper.sources),
        )
    )
    return session.scalar(stmt)


def get_feed_stats(session: Session, *, today: date) -> FeedStats:
    research = Paper.is_research.is_(True)
    total_research = int(session.scalar(select(func.count(Paper.id)).where(research)) or 0)
    today_new = int(
        session.scalar(
            select(func.count(Paper.id)).where(research, Paper.online_date == today)
        )
        or 0
    )
    last_seven = int(
        session.scalar(
            select(func.count(Paper.id)).where(
                research, Paper.online_date >= today - timedelta(days=6)
            )
        )
        or 0
    )
    pending_abstract = int(
        session.scalar(
            select(func.count(Paper.id)).where(research, Paper.has_abstract.is_(False))
        )
        or 0
    )
    tracked = int(
        session.scalar(
            select(func.count(Journal.id)).where(Journal.is_tracked.is_(True))
        )
        or 0
    )
    journals_with_errors = int(
        session.scalar(
            select(func.count(JournalSyncState.journal_id)).where(
                JournalSyncState.consecutive_failures > 0
            )
        )
        or 0
    )
    latest_online_date = session.scalar(select(func.max(Paper.online_date)))
    latest_success_at = session.scalar(select(func.max(JournalSyncState.last_success_at)))
    return FeedStats(
        total_research=total_research,
        today_new=today_new,
        last_seven_days=last_seven,
        pending_abstract=pending_abstract,
        tracked_journals=tracked,
        journals_with_errors=journals_with_errors,
        latest_online_date=latest_online_date,
        latest_success_at=latest_success_at,
    )


def list_recent_jobs(session: Session, limit: int = 20) -> list[Job]:
    return list(session.scalars(select(Job).order_by(Job.id.desc()).limit(limit)).all())


def get_active_job_counts(session: Session) -> dict[str, int]:
    rows = session.execute(select(Job.status, func.count(Job.id)).group_by(Job.status)).all()
    counts = {"queued": 0, "running": 0, "succeeded": 0, "failed": 0}
    for status, count in rows:
        counts[str(status)] = int(count)
    return counts
