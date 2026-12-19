from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.catalog.repository import list_journals
from app.core.timeutil import local_today, to_local
from app.jobs.dispatch import enqueue_backfill, enqueue_immediate_daily
from app.papers.repository import (
    get_feed_stats,
    get_paper,
    list_papers,
    list_recent_jobs,
)
from app.runtime import Runtime

WEB_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))

PAGE_SIZE = 25

JOB_LABELS = {
    "backfill": "三个月回溯",
    "daily_ingest": "每日增量抓取",
}
JOB_STATUS_LABELS = {
    "queued": "排队中",
    "running": "执行中",
    "succeeded": "已完成",
    "failed": "失败",
    "canceled": "已取消",
}


def _fmt_date(value: date | None) -> str:
    return value.isoformat() if value else "—"


def _fmt_local(value: datetime | None, tz_name: str) -> str:
    if value is None:
        return "—"
    local = to_local(value, tz_name)
    return local.strftime("%Y-%m-%d %H:%M") if local else "—"


def _field_tone(field: str | None) -> str:
    text = (field or "").lower()
    if "account" in text:
        return "acc"
    if "financ" in text:
        return "fin"
    if "information" in text or "computing" in text:
        return "is"
    if "market" in text:
        return "mkt"
    if "operation" in text:
        return "ops"
    return "mgmt"


def _job_label(value: str) -> str:
    return JOB_LABELS.get(value, value)


def _job_status_label(value: str) -> str:
    return JOB_STATUS_LABELS.get(value, value)


templates.env.filters["fmt_date"] = _fmt_date
templates.env.filters["fmt_local"] = _fmt_local
templates.env.filters["field_tone"] = _field_tone
templates.env.filters["job_label"] = _job_label
templates.env.filters["job_status_label"] = _job_status_label

router = APIRouter(include_in_schema=False)


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


def _base_context(request: Request, rt: Runtime, *, active_nav: str) -> dict[str, Any]:
    return {
        "request": request,
        "settings": rt.settings,
        "app_name": rt.settings.app_name,
        "app_version": rt.settings.app_version,
        "active_nav": active_nav,
        "tz": rt.settings.timezone,
    }


@router.get("/", response_class=HTMLResponse, name="paper_list")
def paper_list(
    request: Request,
    journal: str = "",
    days: str = "30",
    include_non_research: bool = False,
    page: int = 1,
) -> HTMLResponse:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    if days in {"", "all", "0"}:
        days_value: int | None = None
        days_param = "all"
    else:
        try:
            days_value = max(1, int(days))
        except ValueError:
            days_value = 30
        days_param = str(days_value)
    page = max(page, 1)
    selected_journal = journal.strip()
    with rt.session() as session:
        stats = get_feed_stats(session, today=today)
        journals = list_journals(session)
        tracked_journals = [j for j in journals if j.is_tracked]
        items, total = list_papers(
            session,
            journal_code=selected_journal or None,
            days=days_value,
            today=today,
            include_non_research=include_non_research,
            page=page,
            page_size=PAGE_SIZE,
        )
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        if page > total_pages and total > 0:
            page = total_pages
            items, total = list_papers(
                session,
                journal_code=selected_journal or None,
                days=days_value,
                today=today,
                include_non_research=include_non_research,
                page=page,
                page_size=PAGE_SIZE,
            )
        recent_jobs = list_recent_jobs(session, limit=5)
        active_job = next((j for j in recent_jobs if j.status in {"queued", "running"}), None)
        job_view = None
        if active_job is not None:
            job_view = {
                "id": active_job.id,
                "type": active_job.type,
                "type_label": _job_label(active_job.type),
                "status": active_job.status,
                "status_label": _job_status_label(active_job.status),
                "progress": active_job.progress_json or {},
                "attempts": active_job.attempts,
            }
        context = _base_context(request, rt, active_nav="papers")
        context.update(
            {
                "stats": stats,
                "papers": items,
                "journals": tracked_journals,
                "selected_journal": selected_journal,
                "days_param": days_param,
                "include_non_research": include_non_research,
                "total": total,
                "page": page,
                "total_pages": total_pages,
                "today": today,
                "latest_success_label": _fmt_local(stats.latest_success_at, rt.settings.timezone),
                "active_job": job_view,
            }
        )
        return templates.TemplateResponse(request, "index.html", context)


@router.get("/papers/{paper_id}", response_class=HTMLResponse, name="paper_detail")
def paper_detail(request: Request, paper_id: int) -> HTMLResponse:
    rt = _rt(request)
    with rt.session() as session:
        paper = get_paper(session, paper_id)
        if paper is None:
            raise HTTPException(status_code=404, detail="Paper not found")
        context = _base_context(request, rt, active_nav="papers")
        context.update({"paper": paper})
        return templates.TemplateResponse(request, "paper_detail.html", context)


@router.get("/status", response_class=HTMLResponse, name="status")
def status_page(request: Request) -> HTMLResponse:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    with rt.session() as session:
        stats = get_feed_stats(session, today=today)
        journals = list_journals(session)
        jobs = list_recent_jobs(session, limit=25)
        job_views = []
        for job in jobs:
            progress = job.progress_json or {}
            job_views.append(
                {
                    "id": job.id,
                    "type": job.type,
                    "type_label": _job_label(job.type),
                    "status": job.status,
                    "status_label": _job_status_label(job.status),
                    "attempts": job.attempts,
                    "max_attempts": job.max_attempts,
                    "progress": progress,
                    "progress_text": _progress_text(job.type, job.status, progress),
                    "last_error": job.last_error,
                    "created_at": _fmt_local(job.created_at, rt.settings.timezone),
                    "finished_at": _fmt_local(job.finished_at, rt.settings.timezone),
                    "result": job.result_json or {},
                }
            )
        journal_views = []
        for journal in journals:
            state = journal.sync_state
            if state is None or (state.last_attempt_at is None and state.last_success_at is None):
                state_key, state_label = "idle", "等待首次抓取"
            elif state.last_error:
                state_key, state_label = "error", f"异常（连续 {state.consecutive_failures} 次）"
            elif not journal.is_tracked:
                state_key, state_label = "paused", "已暂停"
            else:
                state_key, state_label = "ok", "正常"
            if not journal.is_tracked:
                state_key, state_label = "paused", "已暂停"
            journal_views.append(
                {
                    "id": journal.id,
                    "code": journal.code,
                    "short_name": journal.short_name,
                    "name": journal.name,
                    "field": journal.field,
                    "publisher": journal.publisher,
                    "is_tracked": journal.is_tracked,
                    "state_key": state_key,
                    "state_label": state_label,
                    "last_success": _fmt_local(state.last_success_at, rt.settings.timezone) if state else "—",
                    "last_attempt": _fmt_local(state.last_attempt_at, rt.settings.timezone) if state else "—",
                    "last_new_count": state.last_new_count if state else 0,
                    "last_fetched_count": state.last_fetched_count if state else 0,
                    "last_enriched_count": state.last_enriched_count if state else 0,
                    "last_error": state.last_error if state else None,
                }
            )
        context = _base_context(request, rt, active_nav="status")
        context.update(
            {
                "stats": stats,
                "journals": journal_views,
                "jobs": job_views,
                "latest_success_label": _fmt_local(stats.latest_success_at, rt.settings.timezone),
                "queued_notice": request.query_params.get("queued"),
                "backfill_days": rt.settings.backfill_days,
            }
        )
        return templates.TemplateResponse(request, "status.html", context)


def _progress_text(job_type: str, job_status: str, progress: dict[str, Any]) -> str:
    if job_status == "queued":
        return "等待执行"
    if job_status == "succeeded":
        if job_type == "backfill":
            return f"完成 · 新增 {progress.get('new_papers', 0)} 篇"
        return "已完成"
    if job_status == "failed":
        return "失败"
    total = progress.get("total")
    index = progress.get("index")
    if total:
        current = progress.get("current_journal_name") or progress.get("current_journal") or ""
        return f"处理中 {index}/{total}" + (f" · {current}" if current else "")
    return "执行中"


@router.post("/actions/ingest", name="action_ingest")
def action_ingest(request: Request) -> RedirectResponse:
    rt = _rt(request)
    job, _created = enqueue_immediate_daily(rt.settings, rt.queue)
    return RedirectResponse(url=f"/status?queued={job.id}", status_code=303)


@router.post("/actions/backfill", name="action_backfill")
def action_backfill(
    request: Request,
    days: int = Form(default=90),
    force: bool = Form(default=False),
) -> RedirectResponse:
    rt = _rt(request)
    days = max(1, min(int(days), 365))
    job, _created = enqueue_backfill(rt.settings, rt.queue, days=days, force=force)
    return RedirectResponse(url=f"/status?queued={job.id}", status_code=303)
