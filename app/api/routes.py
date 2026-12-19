from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.ai.errors import AIConfigError
from app.analytics.service import build_overview
from app.catalog.models import Journal
from app.catalog.repository import list_journals
from app.core.timeutil import local_today, to_local
from app.jobs.dispatch import enqueue_backfill, enqueue_immediate_daily
from app.papers.models import Paper
from app.papers.repository import get_feed_stats, get_paper, list_papers, list_recent_jobs
from app.runtime import Runtime
from app.topics.service import TopicValidationError

router = APIRouter(prefix="/api/v1", tags=["api"])


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


class IngestRequest(BaseModel):
    days: int | None = Field(default=None, ge=1, le=365)
    force: bool = False


@router.get("/health")
def health(request: Request) -> dict[str, Any]:
    rt = _rt(request)
    return {"status": "ok", "app": rt.settings.app_name, "version": rt.settings.app_version}


def _paper_summary(paper: Paper) -> dict[str, Any]:
    quick = paper.quick_read
    read_state = paper.user_state
    relevance = sorted(
        [row for row in paper.relevance_rows if row.topic is not None and row.topic.is_active],
        key=lambda row: (-int(row.score), row.topic_id),
    )
    return {
        "id": paper.id,
        "doi": paper.doi,
        "title": paper.title,
        "journal": {
            "code": paper.journal.code if paper.journal else None,
            "name": paper.journal.name if paper.journal else None,
            "short_name": paper.journal.short_name if paper.journal else None,
        },
        "authors": [a.display_name for a in paper.authors],
        "abstract": paper.abstract,
        "has_abstract": paper.has_abstract,
        "online_date": paper.online_date.isoformat() if paper.online_date else None,
        "online_date_source": paper.online_date_source,
        "online_date_precision": paper.online_date_precision,
        "print_date": paper.print_date.isoformat() if paper.print_date else None,
        "item_type": paper.item_type_raw,
        "is_research": paper.is_research,
        "url": paper.url,
        "first_seen_at": paper.first_seen_at.isoformat() if paper.first_seen_at else None,
        "read": bool(read_state and read_state.read_at),
        "saved": bool(read_state and read_state.saved_at),
        "quick_read": {
            "tldr_zh": quick.tldr_zh,
            "tags": quick.tags_json,
            "method_tags": quick.method_tags_json,
            "input_quality": quick.input_quality,
            "confidence": quick.confidence,
            "model": quick.model,
            "prompt_version": quick.prompt_version,
            "generated_at": quick.generated_at.isoformat() if quick.generated_at else None,
        } if quick else None,
        "relevance": [
            {
                "topic_id": row.topic_id,
                "topic_name": row.topic.name if row.topic else None,
                "score": row.score,
                "label": row.label,
                "reason": row.reason,
                "model": row.model,
                "prompt_version": row.prompt_version,
            }
            for row in relevance
        ],
    }


@router.get("/papers")
def papers(
    request: Request,
    journal: str | None = Query(default=None, description="Journal code, e.g. mnsc"),
    days: str | None = Query(default=None, description="Days window, or 'all'"),
    include_non_research: bool = Query(default=False),
    q: str | None = Query(default=None, max_length=200),
    topic: int | None = Query(default=None),
    unread: bool = Query(default=False),
    saved: bool = Query(default=False),
    recommended: bool = Query(default=False),
    sort: str = Query(default="latest", pattern="^(latest|relevance)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    days_value: int | None
    if days in {None, "", "all", "0"}:
        days_value = None
    else:
        try:
            days_value = max(1, min(int(days), 3650))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="days must be a positive integer or 'all'") from exc
    with rt.session() as session:
        items, total = list_papers(
            session,
            journal_code=journal,
            days=days_value,
            today=today,
            include_non_research=include_non_research,
            page=page,
            page_size=page_size,
            q=q,
            unread_only=unread,
            saved_only=saved,
            topic_id=topic,
            recommended_only=recommended,
            sort=sort if topic is not None else "latest",
        )
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": [_paper_summary(p) for p in items],
        }


@router.get("/papers/{paper_id}")
def paper_detail(request: Request, paper_id: int) -> dict[str, Any]:
    rt = _rt(request)
    with rt.session() as session:
        paper = get_paper(session, paper_id)
        if paper is None:
            raise HTTPException(status_code=404, detail="Paper not found")
        data = _paper_summary(paper)
        data["authors_detail"] = [
            {
                "display_name": a.display_name,
                "given_name": a.given_name,
                "family_name": a.family_name,
                "orcid": a.orcid,
                "affiliation": a.affiliation_text,
            }
            for a in paper.authors
        ]
        data["sources"] = [
            {"source_name": s.source_name, "source_record_id": s.source_record_id,
             "source_url": s.source_url, "first_seen_at": s.first_seen_at.isoformat()}
            for s in paper.sources
        ]
        deep = None
        if rt.ai is not None:
            deep_row = rt.ai.get_deep_read(session, paper)
            if deep_row is not None:
                deep = {
                    "template_code": deep_row.template_code,
                    "result": deep_row.result_json,
                    "model": deep_row.model,
                    "prompt_version": deep_row.prompt_version,
                    "generated_at": deep_row.generated_at.isoformat(),
                }
        data["deep_read"] = deep
        return data


@router.get("/status")
def status(request: Request) -> dict[str, Any]:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    with rt.session() as session:
        stats = get_feed_stats(session, today=today)
        journals = list_journals(session)
        jobs = list_recent_jobs(session, limit=20)
        return {
            "stats": {
                "total_research": stats.total_research,
                "today_new": stats.today_new,
                "last_seven_days": stats.last_seven_days,
                "pending_abstract": stats.pending_abstract,
                "unread_count": stats.unread_count,
                "saved_count": stats.saved_count,
                "ai_assessed": stats.ai_assessed,
                "tracked_journals": stats.tracked_journals,
                "journals_with_errors": stats.journals_with_errors,
                "latest_online_date": stats.latest_online_date.isoformat() if stats.latest_online_date else None,
                "latest_success_at": to_local(stats.latest_success_at, rt.settings.timezone).isoformat()
                if stats.latest_success_at else None,
            },
            "journals": [
                {
                    "code": j.code,
                    "name": j.name,
                    "field": j.field,
                    "publisher": j.publisher,
                    "is_tracked": j.is_tracked,
                    "last_success_at": to_local(j.sync_state.last_success_at, rt.settings.timezone).isoformat()
                    if j.sync_state and j.sync_state.last_success_at else None,
                    "last_error": j.sync_state.last_error if j.sync_state else None,
                    "consecutive_failures": j.sync_state.consecutive_failures if j.sync_state else 0,
                }
                for j in journals
            ],
            "jobs": [
                {
                    "id": job.id, "type": job.type, "status": job.status,
                    "attempts": job.attempts, "max_attempts": job.max_attempts,
                    "progress": job.progress_json, "last_error": job.last_error,
                    "created_at": job.created_at.isoformat() if job.created_at else None,
                    "finished_at": job.finished_at.isoformat() if job.finished_at else None,
                }
                for job in jobs
            ],
            "ai": {
                "configured": bool(rt.ai and rt.ai.configured),
                "auto_enabled": rt.settings.ai_auto_enabled,
                "usage": rt.ai.usage_summary().as_dict() if rt.ai is not None else None,
            },
        }


@router.post("/backfills")
def create_backfill(request: Request, payload: IngestRequest | None = None) -> dict[str, Any]:
    rt = _rt(request)
    payload = payload or IngestRequest()
    job, created = enqueue_backfill(rt.settings, rt.queue, days=payload.days, force=payload.force)
    return {"job_id": job.id, "created": created, "status": job.status, "idempotency_key": job.idempotency_key}


@router.post("/ingestions")
def create_ingestion(request: Request) -> dict[str, Any]:
    rt = _rt(request)
    job, created = enqueue_immediate_daily(rt.settings, rt.queue)
    return {"job_id": job.id, "created": created, "status": job.status, "idempotency_key": job.idempotency_key}


# --------------------------------------------------------------------- M2 API

class TopicCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    include_keywords: list[str] | str | None = None
    exclude_keywords: list[str] | str | None = None
    push_threshold: int = Field(default=80, ge=0, le=100)
    is_active: bool = True
    journal_codes: list[str] = Field(default_factory=list)


class TopicUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    include_keywords: list[str] | str | None = None
    exclude_keywords: list[str] | str | None = None
    push_threshold: int | None = Field(default=None, ge=0, le=100)
    is_active: bool | None = None
    journal_codes: list[str] | None = None


def _topic_payload(rt: Runtime, topic_id: int) -> dict[str, Any]:
    assert rt.topics is not None
    with rt.session() as session:
        topic = rt.topics.get_topic(session, topic_id)
        if topic is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        stats = rt.topics.stats_for_topic(session, topic)
        journal_ids = [tj.journal_id for tj in topic.journals]
        codes = list(
            session.scalars(
                select(Journal.code).where(Journal.id.in_(journal_ids))
            ).all()
        ) if journal_ids else []
        return {
            "id": topic.id,
            "slug": topic.slug,
            "name": topic.name,
            "description": topic.description,
            "include_keywords": topic.include_keywords_json or [],
            "exclude_keywords": topic.exclude_keywords_json or [],
            "push_threshold": topic.push_threshold,
            "is_active": topic.is_active,
            "journal_codes": codes,
            "stats": stats.as_dict(),
        }


@router.get("/topics")
def api_list_topics(request: Request) -> dict[str, Any]:
    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        topics = rt.topics.list_topics(session)
        items = []
        for topic in topics:
            stats = rt.topics.stats_for_topic(session, topic)
            items.append(
                {
                    "id": topic.id,
                    "name": topic.name,
                    "description": topic.description,
                    "include_keywords": topic.include_keywords_json or [],
                    "exclude_keywords": topic.exclude_keywords_json or [],
                    "push_threshold": topic.push_threshold,
                    "is_active": topic.is_active,
                    "stats": stats.as_dict(),
                }
            )
    return {"items": items}


@router.post("/topics")
def api_create_topic(request: Request, payload: TopicCreateRequest) -> dict[str, Any]:
    rt = _rt(request)
    assert rt.topics is not None
    try:
        topic = rt.topics.create_topic(
            name=payload.name,
            description=payload.description,
            include_keywords=payload.include_keywords,
            exclude_keywords=payload.exclude_keywords,
            push_threshold=payload.push_threshold,
            is_active=payload.is_active,
            journal_codes=payload.journal_codes,
        )
    except TopicValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if rt.ai is not None:
        rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
    return _topic_payload(rt, topic.id)


@router.patch("/topics/{topic_id}")
def api_update_topic(request: Request, topic_id: int, payload: TopicUpdateRequest) -> dict[str, Any]:
    rt = _rt(request)
    assert rt.topics is not None
    try:
        rt.topics.update_topic(topic_id, **payload.model_dump(exclude_unset=True))
    except TopicValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if rt.ai is not None:
        rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
    return _topic_payload(rt, topic_id)


@router.delete("/topics/{topic_id}")
def api_delete_topic(request: Request, topic_id: int) -> dict[str, Any]:
    rt = _rt(request)
    assert rt.topics is not None
    if not rt.topics.delete_topic(topic_id):
        raise HTTPException(status_code=404, detail="Topic not found")
    return {"deleted": True, "topic_id": topic_id}


@router.post("/papers/{paper_id}/read")
def api_mark_read(request: Request, paper_id: int) -> dict[str, Any]:
    rt = _rt(request)
    ok = rt.library.set_read(paper_id, True) if rt.library is not None else False
    if not ok:
        raise HTTPException(status_code=404, detail="Paper not found")
    return {"paper_id": paper_id, "read": True}


@router.delete("/papers/{paper_id}/read")
def api_mark_unread(request: Request, paper_id: int) -> dict[str, Any]:
    rt = _rt(request)
    ok = rt.library.set_read(paper_id, False) if rt.library is not None else False
    if not ok:
        raise HTTPException(status_code=404, detail="Paper not found")
    return {"paper_id": paper_id, "read": False}


@router.post("/papers/{paper_id}/save")
def api_mark_saved(request: Request, paper_id: int) -> dict[str, Any]:
    rt = _rt(request)
    ok = rt.library.set_saved(paper_id, True) if rt.library is not None else False
    if not ok:
        raise HTTPException(status_code=404, detail="Paper not found")
    return {"paper_id": paper_id, "saved": True}


@router.delete("/papers/{paper_id}/save")
def api_mark_unsaved(request: Request, paper_id: int) -> dict[str, Any]:
    rt = _rt(request)
    ok = rt.library.set_saved(paper_id, False) if rt.library is not None else False
    if not ok:
        raise HTTPException(status_code=404, detail="Paper not found")
    return {"paper_id": paper_id, "saved": False}


@router.get("/usage")
def api_usage(request: Request) -> dict[str, Any]:
    rt = _rt(request)
    if rt.ai is None:
        raise HTTPException(status_code=503, detail="AI service unavailable")
    data = rt.ai.usage_summary().as_dict()
    data["configured"] = rt.ai.configured
    data["auto_enabled"] = rt.settings.ai_auto_enabled
    data["model"] = rt.settings.llm_model
    return data


@router.post("/ai/enqueue-pending")
def api_enqueue_pending(request: Request) -> dict[str, Any]:
    rt = _rt(request)
    if rt.ai is None:
        raise HTTPException(status_code=503, detail="AI service unavailable")
    return rt.ai.enqueue_pending_quick_reviews(respect_auto=False)


@router.post("/papers/{paper_id}/deep-read")
def api_request_deep_read(request: Request, paper_id: int) -> dict[str, Any]:
    rt = _rt(request)
    if rt.ai is None:
        raise HTTPException(status_code=503, detail="AI service unavailable")
    try:
        job, created = rt.ai.enqueue_deep_read(paper_id)
    except AIConfigError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job_id": job.id, "created": created, "status": job.status}


@router.get("/analytics")
def api_analytics(
    request: Request,
    days: str = Query(default="90"),
    journal: str | None = Query(default=None),
    field: str | None = Query(default=None),
) -> dict[str, Any]:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    days_value: int | None
    if days in {"", "all", "0"}:
        days_value = None
    else:
        try:
            days_value = max(1, min(int(days), 3650))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="days must be a positive integer or 'all'") from exc
    with rt.session() as session:
        return build_overview(session, today=today, days=days_value, journal_code=journal, field=field)
