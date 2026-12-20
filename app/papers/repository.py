from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.ai.models import PaperQuickRead
from app.catalog.models import Journal, JournalSyncState
from app.jobs.models import Job
from app.library.models import PaperUserState
from app.papers.models import Paper, PaperAuthor
from app.topics.models import Topic, TopicPaperMatch, TopicRelevance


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
    unread_count: int = 0
    saved_count: int = 0
    ai_assessed: int = 0


@dataclass
class SavedStats:
    total: int = 0
    unread: int = 0
    read: int = 0
    journals: int = 0


@dataclass
class QueueCounts:
    """Read-only counts for the home-page queues (research papers only)."""

    recommended_unread_recent: int = 0
    recommended_unread_all: int = 0
    low_unread: int = 0
    today_new: int = 0


def _like_pattern(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _qualifying_relevance_query(*, topic_id: int | None = None):
    """Papers with at least one active-topic score at/above that topic's push_threshold."""
    query = (
        select(TopicRelevance.paper_id)
        .join(Topic, Topic.id == TopicRelevance.topic_id)
        .where(Topic.is_active.is_(True), TopicRelevance.score >= Topic.push_threshold)
    )
    if topic_id is not None:
        query = query.where(TopicRelevance.topic_id == topic_id)
    return query


def _relevance_score_expr(*, topic_id: int | None):
    """Correlated score used by sort="relevance".

    With a selected topic the existing per-topic score is kept. Without one, the paper's
    highest score across active topics is used; papers without such a score yield NULL.
    """
    if topic_id is not None:
        return (
            select(TopicRelevance.score)
            .where(TopicRelevance.paper_id == Paper.id, TopicRelevance.topic_id == topic_id)
            .correlate(Paper)
            .scalar_subquery()
        )
    return (
        select(func.max(TopicRelevance.score))
        .select_from(TopicRelevance)
        .join(Topic, Topic.id == TopicRelevance.topic_id)
        .where(TopicRelevance.paper_id == Paper.id, Topic.is_active.is_(True))
        .correlate(Paper)
        .scalar_subquery()
    )


def _base_conditions(
    *,
    journal_code: str | None,
    days: int | None,
    today: date,
    include_non_research: bool,
    q: str | None = None,
    unread_only: bool = False,
    read_only: bool = False,
    saved_only: bool = False,
    topic_id: int | None = None,
    recommended_only: bool = False,
    low_score_only: bool = False,
) -> list:
    conditions = []
    if not include_non_research:
        conditions.append(Paper.is_research.is_(True))
    if journal_code:
        conditions.append(Journal.code == journal_code)
    if days and days > 0:
        conditions.append(Paper.online_date >= today - timedelta(days=days - 1))
    if topic_id is not None:
        conditions.append(
            Paper.id.in_(select(TopicPaperMatch.paper_id).where(TopicPaperMatch.topic_id == topic_id))
        )
    if recommended_only and low_score_only:
        # The recommended and low-score queues are mutually exclusive: no paper can be both.
        conditions.append(false())
    elif recommended_only:
        conditions.append(Paper.id.in_(_qualifying_relevance_query(topic_id=topic_id)))
    elif low_score_only:
        # Low-score candidate: scored on at least one active topic, but on no active topic
        # does the paper reach that topic's own push_threshold. Scores on inactive topics
        # are ignored on both sides, and a single qualifying active-topic score disqualifies
        # the paper even when other active topics scored it below their thresholds.
        has_active_score = (
            select(TopicRelevance.paper_id)
            .join(Topic, Topic.id == TopicRelevance.topic_id)
            .where(Topic.is_active.is_(True), TopicRelevance.paper_id == Paper.id)
            .correlate(Paper)
            .exists()
        )
        has_qualifying_score = (
            select(TopicRelevance.paper_id)
            .join(Topic, Topic.id == TopicRelevance.topic_id)
            .where(
                Topic.is_active.is_(True),
                TopicRelevance.paper_id == Paper.id,
                TopicRelevance.score >= Topic.push_threshold,
            )
            .correlate(Paper)
            .exists()
        )
        conditions.append(has_active_score)
        conditions.append(~has_qualifying_score)
    if unread_only:
        conditions.append(
            ~Paper.id.in_(
                select(PaperUserState.paper_id).where(PaperUserState.read_at.is_not(None))
            )
        )
    if read_only:
        conditions.append(
            Paper.id.in_(
                select(PaperUserState.paper_id).where(PaperUserState.read_at.is_not(None))
            )
        )
    if saved_only:
        conditions.append(
            Paper.id.in_(
                select(PaperUserState.paper_id).where(PaperUserState.saved_at.is_not(None))
            )
        )
    if q and q.strip():
        pattern = _like_pattern(q.strip()[:200])
        author_ids = select(PaperAuthor.paper_id).where(
            or_(
                PaperAuthor.display_name.ilike(pattern, escape="\\"),
                PaperAuthor.affiliation_text.ilike(pattern, escape="\\"),
            )
        )
        journal_ids = select(Journal.id).where(
            or_(
                Journal.name.ilike(pattern, escape="\\"),
                Journal.short_name.ilike(pattern, escape="\\"),
                Journal.field.ilike(pattern, escape="\\"),
            )
        )
        conditions.append(
            or_(
                Paper.title.ilike(pattern, escape="\\"),
                Paper.abstract.ilike(pattern, escape="\\"),
                Paper.doi.ilike(pattern, escape="\\"),
                Paper.id.in_(author_ids),
                Paper.journal_id.in_(journal_ids),
            )
        )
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
    q: str | None = None,
    unread_only: bool = False,
    read_only: bool = False,
    saved_only: bool = False,
    topic_id: int | None = None,
    recommended_only: bool = False,
    low_score_only: bool = False,
    sort: str = "latest",
) -> tuple[list[Paper], int]:
    page = max(page, 1)
    conditions = _base_conditions(
        journal_code=journal_code,
        days=days,
        today=today,
        include_non_research=include_non_research,
        q=q,
        unread_only=unread_only,
        read_only=read_only,
        saved_only=saved_only,
        topic_id=topic_id,
        recommended_only=recommended_only,
        low_score_only=low_score_only,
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
        .options(
            selectinload(Paper.journal),
            selectinload(Paper.authors),
            selectinload(Paper.quick_read),
            selectinload(Paper.user_state),
            selectinload(Paper.relevance_rows).selectinload(TopicRelevance.topic),
        )
    )
    if sort == "relevance":
        score_expr = _relevance_score_expr(topic_id=topic_id)
        if topic_id is not None:
            # Topic view: keep the existing per-topic score ordering.
            stmt = stmt.order_by(
                score_expr.is_(None).asc(),
                score_expr.desc(),
                Paper.online_date.is_(None).asc(),
                Paper.online_date.desc(),
                Paper.id.desc(),
            )
        else:
            # Global relevance: highest active-topic score first, unscored papers last.
            stmt = stmt.order_by(
                score_expr.is_(None).asc(),
                score_expr.desc(),
                Paper.online_date.is_(None).asc(),
                Paper.online_date.desc(),
                Paper.first_seen_at.desc(),
                Paper.id.desc(),
            )
    else:
        stmt = stmt.order_by(
            Paper.online_date.is_(None).asc(),
            Paper.online_date.desc(),
            Paper.first_seen_at.desc(),
            Paper.id.desc(),
        )
    stmt = stmt.limit(page_size).offset((page - 1) * page_size)
    items = list(session.scalars(stmt).all())
    return items, total


def get_saved_stats(session: Session) -> SavedStats:
    """Counts for the favorites (reading list) view only; independent of feed stats."""
    rows = session.execute(
        select(Paper.id, PaperUserState.read_at, PaperUserState.saved_at, Paper.journal_id)
        .join(PaperUserState, PaperUserState.paper_id == Paper.id)
        .where(PaperUserState.saved_at.is_not(None))
        .order_by(PaperUserState.saved_at.desc(), Paper.id.desc())
    ).all()
    total = len(rows)
    read = sum(1 for _paper_id, read_at, _saved_at, _journal_id in rows if read_at is not None)
    return SavedStats(
        total=total,
        read=read,
        unread=total - read,
        journals=len({journal_id for _pid, _r, _s, journal_id in rows}),
    )


def get_paper(session: Session, paper_id: int) -> Paper | None:
    stmt = (
        select(Paper)
        .where(Paper.id == paper_id)
        .options(
            selectinload(Paper.journal),
            selectinload(Paper.authors),
            selectinload(Paper.sources),
            selectinload(Paper.quick_read),
            selectinload(Paper.deep_reads),
            selectinload(Paper.relevance_rows).selectinload(TopicRelevance.topic),
            selectinload(Paper.user_state),
        )
    )
    return session.scalar(stmt)


def get_feed_stats(session: Session, *, today: date) -> FeedStats:
    research = Paper.is_research.is_(True)
    total_research = int(session.scalar(select(func.count(Paper.id)).where(research)) or 0)
    today_new = int(
        session.scalar(select(func.count(Paper.id)).where(research, Paper.online_date == today)) or 0
    )
    last_seven = int(
        session.scalar(
            select(func.count(Paper.id)).where(research, Paper.online_date >= today - timedelta(days=6))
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
        session.scalar(select(func.count(Journal.id)).where(Journal.is_tracked.is_(True))) or 0
    )
    journals_with_errors = int(
        session.scalar(
            select(func.count(JournalSyncState.journal_id)).where(
                JournalSyncState.consecutive_failures > 0
            )
        )
        or 0
    )
    read_count = int(
        session.scalar(
            select(func.count(PaperUserState.paper_id))
            .join(Paper, Paper.id == PaperUserState.paper_id)
            .where(research, PaperUserState.read_at.is_not(None))
        )
        or 0
    )
    saved_count = int(
        session.scalar(
            select(func.count(PaperUserState.paper_id))
            .join(Paper, Paper.id == PaperUserState.paper_id)
            .where(research, PaperUserState.saved_at.is_not(None))
        )
        or 0
    )
    ai_assessed = int(session.scalar(select(func.count(PaperQuickRead.paper_id))) or 0)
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
        unread_count=max(0, total_research - read_count),
        saved_count=saved_count,
        ai_assessed=ai_assessed,
    )


def _count_papers(session: Session, conditions: list) -> int:
    stmt = (
        select(func.count(Paper.id))
        .select_from(Paper)
        .join(Journal, Paper.journal_id == Journal.id)
        .where(*conditions)
    )
    return int(session.scalar(stmt) or 0)


def get_queue_counts(session: Session, *, today: date, recent_days: int = 30) -> QueueCounts:
    """Read-only home-page queue counts; builds COUNT queries and never loads Paper rows.

    Every queue reuses ``_base_conditions`` so a list page and its badge always agree:

    - recommended_unread_recent: active-topic score >= that topic's push_threshold, unread,
      research paper, online within the last ``recent_days`` days (inclusive of today).
    - recommended_unread_all: same recommendation rule, unread, any online date.
    - low_unread: low-score candidate rule, unread, any online date.
    - today_new: research paper with ``online_date == today`` (same as get_feed_stats).
    """
    window = max(1, int(recent_days))
    recommended_recent = _count_papers(
        session,
        _base_conditions(
            journal_code=None,
            days=window,
            today=today,
            include_non_research=False,
            unread_only=True,
            recommended_only=True,
        ),
    )
    recommended_all = _count_papers(
        session,
        _base_conditions(
            journal_code=None,
            days=None,
            today=today,
            include_non_research=False,
            unread_only=True,
            recommended_only=True,
        ),
    )
    low_unread = _count_papers(
        session,
        _base_conditions(
            journal_code=None,
            days=None,
            today=today,
            include_non_research=False,
            unread_only=True,
            low_score_only=True,
        ),
    )
    today_new = _count_papers(
        session,
        _base_conditions(
            journal_code=None,
            days=None,
            today=today,
            include_non_research=False,
        )
        + [Paper.online_date == today],
    )
    return QueueCounts(
        recommended_unread_recent=recommended_recent,
        recommended_unread_all=recommended_all,
        low_unread=low_unread,
        today_new=today_new,
    )


def list_recent_jobs(session: Session, limit: int = 20) -> list[Job]:
    return list(session.scalars(select(Job).order_by(Job.id.desc()).limit(limit)).all())


def get_active_job_counts(session: Session) -> dict[str, int]:
    rows = session.execute(select(Job.status, func.count(Job.id)).group_by(Job.status)).all()
    counts = {"queued": 0, "running": 0, "succeeded": 0, "failed": 0}
    for status, count in rows:
        counts[str(status)] = int(count)
    return counts
