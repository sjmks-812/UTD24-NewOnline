from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.catalog.repository import list_journals
from app.core.timeutil import local_today, to_local
from app.jobs.dispatch import enqueue_backfill, enqueue_immediate_daily
from app.papers.models import Paper
from app.papers.repository import get_feed_stats, get_paper, list_papers, list_recent_jobs
from app.runtime import Runtime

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
    }


@router.get("/papers")
def papers(
    request: Request,
    journal: str | None = Query(default=None, description="Journal code, e.g. mnsc"),
    days: int | None = Query(default=None, ge=1, le=3650),
    include_non_research: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    with rt.session() as session:
        items, total = list_papers(
            session,
            journal_code=journal,
            days=days,
            today=today,
            include_non_research=include_non_research,
            page=page,
            page_size=page_size,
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
