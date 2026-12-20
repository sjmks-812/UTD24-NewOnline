from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from app.catalog.repository import list_journals
from app.core.timeutil import local_today, to_local
from app.jobs.dispatch import enqueue_backfill, enqueue_immediate_daily
from app.papers.repository import (
    get_feed_stats,
    get_paper,
    get_queue_counts,
    get_saved_stats,
    list_papers,
    list_recent_jobs,
)
from app.runtime import Runtime
from app.topics.models import Topic, TopicPaperMatch

WEB_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))

PAGE_SIZE = 25

JOB_LABELS = {
    "backfill": "三个月回溯",
    "daily_ingest": "每日增量抓取",
    "quick_review": "AI 列表速判",
    "deep_read": "AI 建模深读",
    "weekly_digest": "每周主题邮件",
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


def _active_relevance(rows: object) -> list:
    items = list(rows or [])
    active = [row for row in items if getattr(row, "topic", None) is not None and row.topic.is_active]
    return sorted(active, key=lambda row: (-int(row.score), row.topic_id))


templates.env.filters["fmt_date"] = _fmt_date
templates.env.filters["fmt_local"] = _fmt_local
templates.env.filters["field_tone"] = _field_tone
templates.env.filters["job_label"] = _job_label
templates.env.filters["job_status_label"] = _job_status_label
templates.env.filters["active_relevance"] = _active_relevance

router = APIRouter(include_in_schema=False)


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


def _safe_next(next_url: str, fallback: str = "/") -> str:
    candidate = (next_url or "").strip()
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return fallback


def _onboarding_progress(rt: Runtime) -> dict[str, Any]:
    """Lightweight progress for the global navigation; full steps live on /onboarding."""
    today = local_today(rt.settings.timezone)
    with rt.session() as session:
        stats = get_feed_stats(session, today=today)
        active_topics = rt.topics.list_topics(session, active_only=True) if rt.topics is not None else []
    done = sum(
        [
            bool(rt.ai.configured if rt.ai is not None else False),
            bool(active_topics),
            bool(rt.mailer.is_configured() if rt.mailer is not None else False),
            stats.total_research > 0,
        ]
    )
    total = 4
    return {"done": done, "total": total, "complete": done == total}


def _base_context(request: Request, rt: Runtime, *, active_nav: str) -> dict[str, Any]:
    return {
        "request": request,
        "settings": rt.settings,
        "app_name": rt.settings.app_name,
        "app_version": rt.settings.app_version,
        "active_nav": active_nav,
        "tz": rt.settings.timezone,
        "onboarding": _onboarding_progress(rt),
    }


@router.get("/", response_class=HTMLResponse, name="paper_list")
def paper_list(
    request: Request,
    journal: str = "",
    days: str = "",
    include_non_research: bool = False,
    q: str = "",
    topic: str = "",
    unread: bool = False,
    saved: bool = False,
    recommended: bool = False,
    include_read: bool = False,
    sort: str = "",
    page: int = 1,
    view: str = "",
    low: bool = False,
) -> HTMLResponse:
    """Task-first home: recommendation queue, today, all papers, or low-score cleanup."""
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    page = max(page, 1)
    selected_journal = journal.strip()
    search_text = q.strip()[:200]
    try:
        selected_topic = int(topic) if topic else None
    except ValueError:
        selected_topic = None
    raw_view = (view or "").strip().lower()
    legacy_filter_keys = {
        "q", "journal", "topic", "days", "unread", "saved", "recommended",
        "include_non_research", "include_read", "sort",
    }
    legacy_filters_present = any(key in request.query_params for key in legacy_filter_keys)

    with rt.session() as session:
        stats = get_feed_stats(session, today=today)
        journals = list_journals(session)
        tracked_journals = [j for j in journals if j.is_tracked]
        active_topics = rt.topics.list_topics(session, active_only=True) if rt.topics is not None else []
        ai_configured = rt.ai.configured if rt.ai is not None else False
        recommended_ready = bool(active_topics and ai_configured)

        if raw_view in {"recommended", "today", "all", "low"}:
            chosen_view = raw_view
        elif low:
            chosen_view = "low"
        elif recommended:
            chosen_view = "recommended"
        elif raw_view:
            chosen_view = "all"
        elif legacy_filters_present:
            chosen_view = "all"
        elif recommended_ready:
            chosen_view = "recommended"
        else:
            chosen_view = "all"

        # Resolve the task-specific defaults. Recommended starts with unread items
        # from the last 30 days; "all" is the full archive, not a hidden 30-day slice.
        if chosen_view == "recommended":
            if days in {"all", "0"}:
                days_value: int | None = None
                days_param = "all"
            elif days in {"", "30"}:
                days_value, days_param = 30, "30"
            else:
                try:
                    days_value = max(1, int(days))
                    days_param = str(days_value)
                except ValueError:
                    days_value, days_param = 30, "30"
        elif chosen_view == "all":
            if days in {"", "all", "0"}:
                days_value, days_param = None, "all"
            else:
                try:
                    days_value = max(1, int(days))
                    days_param = str(days_value)
                except ValueError:
                    days_value, days_param = None, "all"
        elif chosen_view == "today":
            days_value, days_param = 1, "1"
        else:
            days_value, days_param = None, "all"

        if chosen_view == "recommended":
            recommended_only = True
            unread_only = not include_read
            saved_only = False
            low_score_only = False
            sort_value = "latest" if sort == "latest" else "relevance"
            include_non_research = False
        elif chosen_view == "today":
            recommended_only = False
            unread_only = False
            saved_only = False
            low_score_only = False
            sort_value = "latest"
            include_non_research = False
        elif chosen_view == "low":
            recommended_only = False
            unread_only = True
            saved_only = False
            low_score_only = True
            sort_value = "relevance" if sort == "relevance" else "latest"
            include_non_research = False
        else:
            recommended_only = bool(recommended)
            unread_only = bool(unread)
            saved_only = bool(saved)
            low_score_only = False
            sort_value = "relevance" if sort == "relevance" else "latest"

        query_kwargs: dict[str, Any] = {
            "journal_code": selected_journal or None,
            "days": days_value,
            "today": today,
            "include_non_research": include_non_research,
            "q": search_text or None,
            "unread_only": unread_only,
            "saved_only": saved_only,
            "topic_id": selected_topic,
            "recommended_only": recommended_only,
            "low_score_only": low_score_only,
            "sort": sort_value,
        }
        items, total = list_papers(
            session,
            page=page,
            page_size=PAGE_SIZE,
            **query_kwargs,
        )
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        if page > total_pages and total > 0:
            page = total_pages
            items, total = list_papers(
                session,
                page=page,
                page_size=PAGE_SIZE,
                **query_kwargs,
            )
        queue_counts = get_queue_counts(session, today=today, recent_days=30)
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

        filter_active_count = sum(
            [
                bool(selected_journal),
                bool(selected_topic),
                bool(include_non_research),
                bool(include_read and chosen_view == "recommended"),
                bool(unread_only and chosen_view == "all"),
                bool(saved_only),
                bool(sort_value == "latest" and chosen_view == "recommended"),
                bool(sort_value == "relevance" and chosen_view == "all"),
            ]
        )
        export_params: dict[str, str] = {"days": days_param}
        if include_non_research:
            export_params["include_non_research"] = "true"
        if search_text:
            export_params["q"] = search_text
        if selected_journal:
            export_params["journal"] = selected_journal
        if selected_topic is not None:
            export_params["topic"] = str(selected_topic)
        if unread_only:
            export_params["unread"] = "true"
        if saved_only:
            export_params["saved"] = "true"
        if recommended_only:
            export_params["recommended"] = "true"

        if chosen_view == "recommended":
            queue_kicker = "TODAY'S READING"
            queue_title = "为你推荐"
            queue_lede = (
                "先读最值得看的。这里默认只保留未读、达到主题阈值的论文；"
                "读完标为已读，不感兴趣的直接移出队列。"
                if recommended_ready
                else "推荐队列需要至少一个启用主题和可用的模型 API Key。先完成这两步，系统才能给出相关度与 TL;DR。"
            )
        elif chosen_view == "today":
            queue_kicker = "JUST ONLINE"
            queue_title = "今日新上线"
            queue_lede = "今天刚上线的 UTD24 论文。先扫标题与 AI 速判，再决定是否展开摘要或细读原文。"
        elif chosen_view == "low":
            queue_kicker = "CANDIDATE CLEANUP"
            queue_title = "低分候选"
            queue_lede = "这些论文通过了关键词初筛，但 AI 判断相关度低于各主题阈值。确认不需要后勾选并批量标为已读，清出候选队列。"
        else:
            queue_kicker = "LITERATURE ARCHIVE"
            queue_title = "全部论文"
            queue_lede = "已回溯的全部研究型论文。找某一篇就用上方搜索；只想看今天该读什么，回到「为你推荐」。"

        context = _base_context(request, rt, active_nav="papers")
        context.update(
            {
                "stats": stats,
                "queue_counts": queue_counts,
                "papers": items,
                "journals": tracked_journals,
                "selected_journal": selected_journal,
                "days_param": days_param,
                "include_non_research": include_non_research,
                "q_value": search_text,
                "selected_topic": selected_topic or "",
                "active_topics": active_topics,
                "unread_only": unread_only,
                "saved_only": saved_only,
                "recommended_only": recommended_only,
                "include_read": include_read,
                "low_score_only": low_score_only,
                "view": chosen_view,
                "home_view": chosen_view,
                "sort": sort_value,
                "total": total,
                "page": page,
                "total_pages": total_pages,
                "today": today,
                "queue_kicker": queue_kicker,
                "queue_title": queue_title,
                "queue_lede": queue_lede,
                "recommended_ready": recommended_ready,
                "filters_open": filter_active_count > 0,
                "filter_active_count": filter_active_count,
                "export_query": urlencode(export_params),
                "show_export": chosen_view != "low",
                "low_unread": queue_counts.low_unread,
                "latest_success_label": _fmt_local(stats.latest_success_at, rt.settings.timezone),
                "active_job": job_view,
                "ai_configured": ai_configured,
                "ai_auto_enabled": rt.settings.ai_auto_enabled,
            }
        )
        return templates.TemplateResponse(request, "index.html", context)


@router.get("/saved", response_class=HTMLResponse, name="saved_list")
def saved_list(
    request: Request,
    status: str = "",
    q: str = "",
    page: int = 1,
) -> HTMLResponse:
    """Focused reading-list view: only favorite papers, with favorites-only stats."""
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    status_value = status if status in {"unread", "read"} else "all"
    search_text = q.strip()[:200]
    page = max(page, 1)
    with rt.session() as session:
        saved_stats = get_saved_stats(session)
        query = {
            "days": None,
            "today": today,
            "include_non_research": True,
            "page_size": PAGE_SIZE,
            "q": search_text or None,
            "unread_only": status_value == "unread",
            "read_only": status_value == "read",
            "saved_only": True,
        }
        items, total = list_papers(session, page=page, **query)
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        if page > total_pages and total > 0:
            page = total_pages
            items, total = list_papers(session, page=page, **query)
    export_params: dict[str, str] = {
        "saved": "true",
        "days": "all",
        "include_non_research": "true",
    }
    if search_text:
        export_params["q"] = search_text
    if status_value == "unread":
        export_params["unread"] = "true"
    elif status_value == "read":
        export_params["read_only"] = "true"
    context = _base_context(request, rt, active_nav="saved")
    context.update(
        {
            "papers": items,
            "saved_stats": saved_stats,
            "status": status_value,
            "saved_only": True,
            "unread_only": status_value == "unread",
            "read_only": status_value == "read",
            "q_value": search_text,
            "total": total,
            "page": page,
            "total_pages": total_pages,
            "export_query": urlencode(export_params),
        }
    )
    return templates.TemplateResponse(request, "saved.html", context)


@router.get("/papers/{paper_id}", response_class=HTMLResponse, name="paper_detail")
def paper_detail(request: Request, paper_id: int) -> HTMLResponse:
    rt = _rt(request)
    with rt.session() as session:
        paper = get_paper(session, paper_id)
        if paper is None:
            raise HTTPException(status_code=404, detail="Paper not found")
        deep_read = rt.ai.get_deep_read(session, paper) if rt.ai is not None else None
        relevance = sorted(
            [row for row in paper.relevance_rows if row.topic is not None and row.topic.is_active],
            key=lambda row: (-int(row.score), row.topic_id),
        )
        matched_topics = (
            list(
                session.scalars(
                    select(Topic)
                    .join(TopicPaperMatch, TopicPaperMatch.topic_id == Topic.id)
                    .where(TopicPaperMatch.paper_id == paper_id, Topic.is_active.is_(True))
                ).all()
            )
            if rt.topics is not None
            else []
        )
        # Deep-read state helper lives with the other deep-read routes to keep
        # status rendering and page rendering on the same definition.
        from app.web.topic_routes import paper_deep_context

        deep_context = paper_deep_context(rt, session, paper)
        context = _base_context(request, rt, active_nav="papers")
        context.update(
            {
                "paper": paper,
                "deep_read": deep_read,
                "relevance_rows": relevance,
                "matched_topics": matched_topics,
                "ai_configured": rt.ai.configured if rt.ai is not None else False,
                "deep_status": request.query_params.get("deep"),
                "notice": request.query_params.get("notice"),
            }
        )
        context.update(deep_context)
        return templates.TemplateResponse(request, "paper_detail.html", context)


@router.post("/papers/batch-read", name="batch_read")
async def batch_read(request: Request) -> Any:
    """Mark several papers read in one transaction (used by the low-score cleanup queue)."""
    rt = _rt(request)
    form = await request.form()
    raw_ids = form.getlist("paper_ids")
    paper_ids: list[int] = []
    for raw in raw_ids:
        try:
            paper_ids.append(int(str(raw)))
        except (TypeError, ValueError):
            continue
    try:
        is_read = bool(int(str(form.get("is_read", "1"))))
    except (TypeError, ValueError):
        is_read = True
    updated = rt.library.set_read_many(paper_ids, is_read) if rt.library is not None and paper_ids else 0
    wants_json = (
        request.headers.get("x-requested-with", "").lower() == "fetch"
        or "application/json" in request.headers.get("accept", "").lower()
    )
    if wants_json:
        today = local_today(rt.settings.timezone)
        with rt.session() as session:
            stats = get_feed_stats(session, today=today)
            saved_stats = get_saved_stats(session)
            queue_counts = get_queue_counts(session, today=today, recent_days=30)
        return JSONResponse(
            {
                "ok": True,
                "updated": updated,
                "read": is_read,
                "unread_count": stats.unread_count,
                "saved_count": stats.saved_count,
                "saved_unread": saved_stats.unread,
                "saved_read": saved_stats.read,
                "queue_recommended": queue_counts.recommended_unread_recent,
                "queue_low": queue_counts.low_unread,
            }
        )
    return RedirectResponse(url=_safe_next(str(form.get("next_url") or "/")), status_code=303)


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
