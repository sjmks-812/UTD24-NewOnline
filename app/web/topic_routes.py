from __future__ import annotations

import logging
import math
import uuid
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import TemplateNotFound
from markupsafe import escape as html_escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.errors import AIConfigError
from app.ai.models import AICall
from app.ai.planning import plan_topic_impact
from app.catalog.repository import list_journals
from app.core.timeutil import local_today, utcnow
from app.jobs.models import Job
from app.library.models import PaperUserState
from app.papers.models import Paper
from app.papers.repository import get_feed_stats, get_paper, get_saved_stats, list_papers
from app.runtime import Runtime
from app.topics.service import TopicValidationError
from app.web.routes import PAGE_SIZE, _base_context, _fmt_local, templates

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

DEEP_JOB_TYPE = "deep_read"
DEEP_ERROR_LIMIT = 180
DEEP_NO_KEY_MESSAGE = "尚未配置模型 API Key，请先到设置填写后再生成建模速读。"
_TRUE_VALUES = {"1", "true", "on", "yes"}


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


def _safe_next(next_url: str, fallback: str = "/") -> str:
    """Only allow same-site absolute paths; never redirect to another origin."""

    candidate = (next_url or "").strip()
    if not candidate or "\\" in candidate or any(ord(ch) < 32 for ch in candidate):
        return fallback
    if not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc:
        return fallback
    return candidate


def _wants_json(request: Request) -> bool:
    return (
        request.headers.get("x-requested-with", "").lower() == "fetch"
        or "application/json" in request.headers.get("accept", "").lower()
    )


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _TRUE_VALUES


def _library_payload(rt: Runtime, paper_id: int) -> dict[str, Any]:
    with rt.session() as session:
        state = session.get(PaperUserState, paper_id)
        stats = get_feed_stats(session, today=local_today(rt.settings.timezone))
        saved_stats = get_saved_stats(session)
        return {
            "ok": True,
            "paper_id": paper_id,
            "read": bool(state and state.read_at),
            "saved": bool(state and state.saved_at),
            "unread_count": stats.unread_count,
            "saved_count": stats.saved_count,
            "saved_unread": saved_stats.unread,
            "saved_read": saved_stats.read,
            "saved_journals": saved_stats.journals,
        }


@router.post("/papers/{paper_id}/read")
def set_read(
    request: Request,
    paper_id: int,
    is_read: int = Form(default=1),
    next_url: str = Form(default="/"),
) -> Any:
    rt = _rt(request)
    ok = False
    if rt.library is not None:
        ok = rt.library.set_read(paper_id, bool(is_read))
    if _wants_json(request):
        if not ok:
            return JSONResponse({"ok": False, "error": "paper_not_found"}, status_code=404)
        return JSONResponse(_library_payload(rt, paper_id))
    return RedirectResponse(url=_safe_next(next_url, f"/papers/{paper_id}"), status_code=303)


@router.post("/papers/{paper_id}/save")
def set_saved(
    request: Request,
    paper_id: int,
    is_saved: int = Form(default=1),
    next_url: str = Form(default="/"),
) -> Any:
    rt = _rt(request)
    ok = False
    if rt.library is not None:
        ok = rt.library.set_saved(paper_id, bool(is_saved))
    if _wants_json(request):
        if not ok:
            return JSONResponse({"ok": False, "error": "paper_not_found"}, status_code=404)
        return JSONResponse(_library_payload(rt, paper_id))
    return RedirectResponse(url=_safe_next(next_url, f"/papers/{paper_id}"), status_code=303)


# ---------------------------------------------------------------------------
# F4: on-demand modeling deep read -- JSON fetch API + resumable status
# ---------------------------------------------------------------------------


def _deep_job_prefix(paper_id: int, input_hash: str) -> str:
    return f"deep:{paper_id}:{input_hash[:16]}"


def _latest_deep_job(session: Session, paper_id: int, input_hash: str) -> Job | None:
    """Newest deep_read job for this paper + current input hash (incl. retry keys)."""

    prefix = _deep_job_prefix(paper_id, input_hash)
    stmt = (
        select(Job)
        .where(Job.type == DEEP_JOB_TYPE, Job.idempotency_key.startswith(prefix))
        .order_by(Job.id.desc())
        .limit(1)
    )
    return session.scalar(stmt)


def _short_error(raw: str | None, *, limit: int = DEEP_ERROR_LIMIT) -> str:
    """Readable, bounded one-line error for the UI (never a raw stack trace)."""

    text = " ".join((raw or "").split())
    for prefix in ("PermanentJobError: ", "AIConfigError: ", "LLMError "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if not text:
        return ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _deep_snapshot(rt: Runtime, session: Session, paper: Paper) -> dict[str, Any]:
    """Read-only view of a paper's deep-read cache + latest job for its input hash."""

    ai = rt.ai
    configured = bool(ai is not None and ai.configured)
    deep_read = ai.get_deep_read(session, paper) if ai is not None else None
    input_hash = ai.deep_input_hash(paper) if ai is not None else None
    job: Job | None = None
    if input_hash:
        job = _latest_deep_job(session, paper.id, input_hash)
    raw_error = (job.last_error or "").strip() if job is not None else ""
    attempts = int(job.attempts or 0) if job is not None else 0
    max_attempts = int(job.max_attempts or 0) if job is not None else 0

    if deep_read is not None:
        state = "done"
    elif job is None:
        state = "idle"
    elif job.status in {"queued", "running"}:
        state = job.status
    elif job.status == "failed":
        state = "failed"
    elif job.status == "canceled":
        state = "failed"
    else:
        # e.g. "succeeded" but the current cache is missing/stale: treat as idle so the
        # user can trigger a fresh attempt (the POST handler creates a retry-keyed job).
        state = "idle"

    error_message: str | None = None
    last_error: str | None = None
    if state == "failed":
        short = _short_error(raw_error)
        if not short and job is not None and job.status == "canceled":
            short = "上次生成任务已取消，可点击重试。"
        last_error = short or "上次生成未成功，可点击重试。"
        error_message = last_error
    elif state in {"queued", "running"}:
        # A queued job can carry last_error from a failed attempt (automatic retry);
        # `error` stays empty so the UI does not mistake it for a terminal failure.
        last_error = _short_error(raw_error) or None

    return {
        "deep_read": deep_read,
        "state": state,
        "job": job,
        "job_id": job.id if job is not None else None,
        "attempts": attempts,
        "max_attempts": max_attempts,
        "error": error_message,
        "last_error": last_error,
        "configured": configured,
        "auto_enabled": bool(rt.settings.ai_auto_enabled),
        "input_hash": input_hash,
    }


def paper_deep_context(rt: Runtime, session: Session, paper: Paper) -> dict[str, Any]:
    """Deep-read page context for ``GET /papers/{id}`` (called from routes.paper_detail).

    Returns ``deep_read``, ``deep_state``, ``deep_error`` (non-empty only when
    ``deep_state == "failed"``), ``deep_job_id`` and ``deep_has_cache``.
    ``deep_status`` (the legacy ``?deep=`` query value) is set by the caller.
    """

    snapshot = _deep_snapshot(rt, session, paper)
    return {
        "deep_read": snapshot["deep_read"],
        "deep_state": snapshot["state"],
        "deep_error": snapshot["error"] or "",
        "deep_job_id": snapshot["job_id"],
        "deep_has_cache": snapshot["deep_read"] is not None,
    }


def _fallback_deep_html(deep_read: Any) -> str:
    """Last-resort fragment if ``_deep_read_result.html`` is unavailable on disk."""

    result = getattr(deep_read, "result_json", None) or {}
    rows = [
        ("一句话总结", result.get("summary")),
        ("研究问题", result.get("research_question")),
        ("动机", result.get("motivation")),
        ("方法与模型", result.get("method_model")),
        ("数据 / 实验 / 求解", result.get("data_or_experiment")),
        ("主要发现", result.get("main_findings")),
        ("主要贡献", result.get("contributions")),
        ("潜在关联主题", result.get("related_topics")),
    ]
    items = "".join(
        '<div class="deep-item"><span class="deep-label">{label}</span><p>{value}</p></div>'.format(
            label=html_escape(label), value=html_escape(value or "—")
        )
        for label, value in rows
    )
    return f'<div class="deep-result" data-deep-result><div class="deep-grid">{items}</div></div>'


def _render_deep_html(rt: Runtime, request: Request, paper: Any, deep_read: Any) -> str:
    """Render the shared ``_deep_read_result.html`` fragment for JSON/status responses."""

    context = {
        "request": request,
        "deep_read": deep_read,
        "paper": paper,
        "tz": rt.settings.timezone,
    }
    try:
        template = templates.env.get_template("_deep_read_result.html")
    except TemplateNotFound:
        return _fallback_deep_html(deep_read)
    return template.render(**context)


def _deep_status_payload(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "state": snapshot["state"],
        "job_id": snapshot["job_id"],
        "attempts": snapshot["attempts"],
        "max_attempts": snapshot["max_attempts"],
        "error": snapshot["error"],
        "last_error": snapshot["last_error"],
        "configured": snapshot["configured"],
        "auto_enabled": snapshot["auto_enabled"],
    }


def _enqueue_or_resume_deep_read(rt: Runtime, request: Request, paper_id: int) -> dict[str, Any]:
    """Create/reuse a deep-read job; retry a failed/stale one under a fresh key.

    ``AIService.enqueue_deep_read`` reuses the same idempotency key forever, which
    means a permanently failed job could never be retried.  This helper reuses a
    queued/running job, returns a valid cache, and otherwise enqueues a new job
    with ``...:retry:<timestamp>:<random>`` so the status lookup still finds it
    through the ``deep:{paper_id}:{hash[:16]}`` prefix.
    """

    ai = rt.ai
    assert ai is not None
    action: str
    retry_key: str | None = None
    with rt.session() as session:
        paper = get_paper(session, paper_id)
        if paper is None:
            return {"ok": False, "error": "paper_not_found", "message": "论文不存在", "_status": 404}
        cached = ai.get_deep_read(session, paper)
        input_hash = ai.deep_input_hash(paper)
        latest = _latest_deep_job(session, paper_id, input_hash)

        if cached is not None:
            return {
                "ok": True,
                "state": "done",
                "job_id": latest.id if latest is not None else None,
                "created": False,
                "message": "已有有效的建模速读缓存，可直接查看。",
                "html": _render_deep_html(rt, request, paper, cached),
            }
        if latest is not None and latest.status in {"queued", "running"}:
            return {
                "ok": True,
                "state": latest.status,
                "job_id": latest.id,
                "created": False,
                "message": "建模速读正在排队中，请稍候。"
                if latest.status == "queued"
                else "建模速读正在生成中，请稍候。",
            }
        if latest is None:
            action = "fresh"
        else:
            action = "retry"
            retry_key = (
                f"{_deep_job_prefix(paper_id, input_hash)}:retry:"
                f"{utcnow().strftime('%Y%m%d%H%M%S%f')}:{uuid.uuid4().hex[:8]}"
            )

    # Enqueue outside the read session: queue.enqueue opens its own write session.
    if action == "fresh":
        job, created = ai.enqueue_deep_read(paper_id)
        return {
            "ok": True,
            "state": job.status if job.status in {"queued", "running"} else "queued",
            "job_id": job.id,
            "created": bool(created),
            "message": "已加入高优先级队列，正在生成建模速读。",
        }
    assert retry_key is not None
    job, created = rt.queue.enqueue(
        DEEP_JOB_TYPE,
        {"paper_id": paper_id, "input_hash": input_hash},
        idempotency_key=retry_key,
        priority=50,
        max_attempts=2,
    )
    return {
        "ok": True,
        "state": "queued",
        "job_id": job.id,
        "created": bool(created),
        "message": "已重新加入高优先级队列，正在生成建模速读。"
        if created
        else "已有重试任务，请稍候。",
    }


@router.post("/papers/{paper_id}/deep-read")
def request_deep_read(request: Request, paper_id: int) -> Any:
    rt = _rt(request)
    wants_json = _wants_json(request)
    with rt.session() as session:
        exists = session.get(Paper, paper_id) is not None
    if not exists:
        if wants_json:
            return JSONResponse(
                {"ok": False, "error": "paper_not_found", "message": "论文不存在"}, status_code=404
            )
        raise HTTPException(status_code=404, detail="Paper not found")
    if rt.ai is None or not rt.ai.configured:
        if wants_json:
            return JSONResponse(
                {"ok": False, "error": "nokey", "message": DEEP_NO_KEY_MESSAGE}, status_code=409
            )
        return RedirectResponse(url=f"/papers/{paper_id}?deep=nokey", status_code=303)
    try:
        result = _enqueue_or_resume_deep_read(rt, request, paper_id)
    except AIConfigError as exc:
        message = str(exc) or "AI 服务暂不可用，请稍后重试。"
        if wants_json:
            return JSONResponse({"ok": False, "error": "unavailable", "message": message}, status_code=409)
        return RedirectResponse(url=f"/papers/{paper_id}?deep=nokey", status_code=303)
    if wants_json:
        status_code = int(result.pop("_status", 200))
        return JSONResponse(result, status_code=status_code)
    return RedirectResponse(url=f"/papers/{paper_id}?deep={result.get('state', 'queued')}", status_code=303)


@router.get("/papers/{paper_id}/deep-read/status")
def deep_read_status(request: Request, paper_id: int) -> JSONResponse:
    rt = _rt(request)
    with rt.session() as session:
        paper = get_paper(session, paper_id)
        if paper is None:
            return JSONResponse(
                {"ok": False, "error": "paper_not_found", "message": "论文不存在"}, status_code=404
            )
        snapshot = _deep_snapshot(rt, session, paper)
        payload = _deep_status_payload(snapshot)
        if snapshot["state"] == "done" and snapshot["deep_read"] is not None:
            payload["html"] = _render_deep_html(rt, request, paper, snapshot["deep_read"])
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# Topics: list / preview / create / edit / detail
# ---------------------------------------------------------------------------


@router.get("/topics", response_class=HTMLResponse, name="topic_list")
def topic_list(request: Request) -> HTMLResponse:
    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        topics = rt.topics.list_topics(session)
        views = []
        for topic in topics:
            stats = rt.topics.stats_for_topic(session, topic)
            selected = {tj.journal_id for tj in topic.journals}
            views.append({"topic": topic, "stats": stats, "journal_count": len(selected)})
        context = _base_context(request, rt, active_nav="topics")
        context.update({"topic_views": views, "ai_configured": rt.ai.configured if rt.ai else False})
        return templates.TemplateResponse(request, "topics.html", context)


def _remaining_budget_cny(rt: Runtime) -> float:
    if rt.ai is not None:
        return rt.ai.usage_summary().remaining_cny
    return round(float(rt.settings.llm_monthly_budget_cny), 4)


def _form_context(
    request: Request,
    rt: Runtime,
    *,
    topic: Any | None,
    form_data: dict[str, Any],
    error: str | None = None,
    preview: dict[str, Any] | None = None,
    preview_error: str | None = None,
) -> dict[str, Any]:
    with rt.session() as session:
        journals = [j for j in list_journals(session) if j.is_tracked]
    context = _base_context(request, rt, active_nav="topics")
    ai_configured = bool(rt.ai is not None and rt.ai.configured)
    context.update(
        {
            "topic": topic,
            "journals": journals,
            "form_data": form_data,
            "error": error,
            "selected_journals": set(form_data.get("selected_journals") or []),
            "is_edit": topic is not None,
            "preview": preview,
            "preview_error": preview_error,
            "ai_configured": ai_configured,
            "auto_enabled": bool(rt.settings.ai_auto_enabled),
            "budget_remaining_cny": _remaining_budget_cny(rt),
        }
    )
    return context


def _load_topic(rt: Runtime, topic_id: int | None) -> Any | None:
    if topic_id is None or rt.topics is None:
        return None
    with rt.session() as session:
        return rt.topics.get_topic_with_details(session, topic_id)


def _build_preview(rt: Runtime, *, topic_id: int | None, form_data: dict[str, Any]) -> tuple[Any | None, str | None]:
    """Run the read-only planning helper for submitted form values.

    Returns ``(plan, error)``; never writes to the DB and never calls an LLM.
    """

    try:
        plan = plan_topic_impact(
            rt,
            topic_id=topic_id,
            name=form_data.get("name", ""),
            description=form_data.get("description", ""),
            include_keywords=form_data.get("include_keywords", ""),
            exclude_keywords=form_data.get("exclude_keywords", ""),
            push_threshold=form_data.get("push_threshold", 80),
            is_active=bool(form_data.get("is_active")),
            journal_codes=list(form_data.get("selected_journals") or []),
        )
    except TopicValidationError as exc:
        return None, str(exc)
    return plan, None


def _topic_form_data(
    *,
    name: str,
    description: str,
    include_keywords: str,
    exclude_keywords: str,
    push_threshold: Any,
    is_active: bool,
    journal_codes: list[str],
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "include_keywords": include_keywords,
        "exclude_keywords": exclude_keywords,
        "push_threshold": push_threshold,
        "is_active": is_active,
        "selected_journals": list(journal_codes or []),
    }


def _maybe_evaluate(rt: Runtime, raw: Any) -> dict[str, Any] | None:
    """Explicit "保存并评估": enqueue pending quick reviews only on request + usable AI.

    Returns the enqueue summary when an explicit evaluation was submitted, or
    ``None`` when nothing should be enqueued (not requested, no AI service, no
    configured key, ...).  Never raises: a failed enqueue must not undo the save.
    """

    if not _truthy(raw):
        return None
    if rt.ai is None or not rt.ai.configured:
        return None
    try:
        summary = rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
    except Exception:
        logger.exception("Explicit quick-review enqueue failed after saving a topic")
        return None
    if isinstance(summary, dict) and summary.get("reason") in {
        "llm_api_key_not_configured",
        "queue_not_configured",
    }:
        return None
    return summary if isinstance(summary, dict) else {}


@router.get("/topics/new", response_class=HTMLResponse)
def topic_new(request: Request) -> HTMLResponse:
    rt = _rt(request)
    form_data = _topic_form_data(
        name="",
        description="",
        include_keywords="",
        exclude_keywords="",
        push_threshold=80,
        is_active=True,
        journal_codes=[],
    )
    context = _form_context(request, rt, topic=None, form_data=form_data, preview=None, preview_error=None)
    return templates.TemplateResponse(request, "topic_form.html", context)


@router.post("/topics/preview")
def topic_preview(
    request: Request,
    name: str = Form(default=""),
    description: str = Form(default=""),
    include_keywords: str = Form(default=""),
    exclude_keywords: str = Form(default=""),
    push_threshold: str = Form(default="80"),
    is_active: bool = Form(default=False),
    journal_codes: list[str] = Form(default=[]),
    topic_id: str = Form(default=""),
) -> Any:
    """Read-only impact preview for the topic form (JSON for fetch, full page otherwise)."""

    rt = _rt(request)
    assert rt.topics is not None
    wants_json = _wants_json(request)
    form_data = _topic_form_data(
        name=name,
        description=description,
        include_keywords=include_keywords,
        exclude_keywords=exclude_keywords,
        push_threshold=(push_threshold or "").strip() or 80,
        is_active=is_active,
        journal_codes=journal_codes,
    )

    parsed_topic_id: int | None = None
    raw_topic_id = (topic_id or "").strip()
    if raw_topic_id:
        try:
            parsed_topic_id = int(raw_topic_id)
        except ValueError:
            message = "主题 ID 无效，无法预览"
            if wants_json:
                return JSONResponse({"ok": False, "error": message}, status_code=422)
            context = _form_context(
                request, rt, topic=None, form_data=form_data, preview=None, preview_error=message
            )
            return templates.TemplateResponse(request, "topic_form.html", context, status_code=422)

    plan, preview_error = _build_preview(rt, topic_id=parsed_topic_id, form_data=form_data)
    if plan is None:
        message = preview_error or "无法预览：请检查输入"
        if wants_json:
            return JSONResponse({"ok": False, "error": message}, status_code=422)
        topic = _load_topic(rt, parsed_topic_id)
        context = _form_context(
            request, rt, topic=topic, form_data=form_data, preview=None, preview_error=message
        )
        return templates.TemplateResponse(request, "topic_form.html", context, status_code=422)

    if wants_json:
        return JSONResponse(plan.as_dict())

    topic = _load_topic(rt, parsed_topic_id)
    context = _form_context(
        request, rt, topic=topic, form_data=form_data, preview=plan.as_dict(), preview_error=None
    )
    return templates.TemplateResponse(request, "topic_form.html", context)


@router.post("/topics")
def topic_create(
    request: Request,
    name: str = Form(default=""),
    description: str = Form(default=""),
    include_keywords: str = Form(default=""),
    exclude_keywords: str = Form(default=""),
    push_threshold: int = Form(default=80),
    is_active: bool = Form(default=False),
    journal_codes: list[str] = Form(default=[]),
    evaluate: str = Form(default=""),
) -> Any:
    rt = _rt(request)
    assert rt.topics is not None
    try:
        topic = rt.topics.create_topic(
            name=name,
            description=description,
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
            push_threshold=push_threshold,
            is_active=is_active,
            journal_codes=journal_codes,
        )
    except TopicValidationError as exc:
        form_data = _topic_form_data(
            name=name,
            description=description,
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
            push_threshold=push_threshold,
            is_active=is_active,
            journal_codes=journal_codes,
        )
        context = _form_context(request, rt, topic=None, form_data=form_data, error=str(exc))
        return templates.TemplateResponse(request, "topic_form.html", context, status_code=422)

    # Saving a topic only rebuilds keyword matches.  AI quick reviews are enqueued
    # exclusively when the explicit "保存并评估" action (evaluate=1) was submitted.
    eval_summary = _maybe_evaluate(rt, evaluate)
    params: dict[str, str] = {"notice": "created"}
    if eval_summary is not None:
        params["evaluated"] = "1"
        params["enqueued"] = str(int(eval_summary.get("enqueued", 0) or 0))
    return RedirectResponse(url=f"/topics/{topic.id}?{urlencode(params)}", status_code=303)


def _evaluate_plan_for_topic(rt: Runtime, *, topic: Any, journal_codes: list[str]) -> dict[str, Any] | None:
    """Upper-bound estimate for the explicit "评估待评论文" action on the detail page.

    Passing the saved topic's current values through the same read-only planner
    yields exactly the set of currently pending papers (no invalidation happens
    when nothing changed).
    """

    try:
        plan = plan_topic_impact(
            rt,
            topic_id=topic.id,
            name=topic.name,
            description=topic.description,
            include_keywords=list(topic.include_keywords_json or []),
            exclude_keywords=list(topic.exclude_keywords_json or []),
            push_threshold=topic.push_threshold,
            is_active=topic.is_active,
            journal_codes=journal_codes,
        )
    except TopicValidationError:
        return None
    return plan.as_dict()


@router.get("/topics/{topic_id}", response_class=HTMLResponse, name="topic_detail")
def topic_detail(
    request: Request,
    topic_id: int,
    page: int = 1,
    sort: str = "relevance",
    recommended: bool = False,
) -> HTMLResponse:
    rt = _rt(request)
    assert rt.topics is not None
    today = local_today(rt.settings.timezone)
    page = max(page, 1)
    with rt.session() as session:
        topic = rt.topics.get_topic_with_details(session, topic_id)
        if topic is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        stats = rt.topics.stats_for_topic(session, topic)
        selected_journal_ids = {tj.journal_id for tj in topic.journals}
        all_journals = list_journals(session)
        matched_journals = [j.short_name for j in all_journals if j.id in selected_journal_ids]
        _selected_codes = [j.code for j in all_journals if j.id in selected_journal_ids]
        items, total = list_papers(
            session,
            days=None,
            today=today,
            page=page,
            page_size=PAGE_SIZE,
            topic_id=topic_id,
            recommended_only=recommended,
            sort="relevance" if sort == "relevance" else "latest",
        )
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        if page > total_pages and total > 0:
            page = total_pages
            items, total = list_papers(
                session,
                days=None,
                today=today,
                page=page,
                page_size=PAGE_SIZE,
                topic_id=topic_id,
                recommended_only=recommended,
                sort="relevance" if sort == "relevance" else "latest",
            )
        notice = request.query_params.get("notice")
        if not notice and request.query_params.get("created"):
            # Backwards compatibility with the old `?created=1` redirect.
            notice = "created"
        evaluated = _truthy(request.query_params.get("evaluated"))
        enqueued_raw = request.query_params.get("enqueued")
        enqueued: int | None = None
        if enqueued_raw is not None and str(enqueued_raw).strip() != "":
            try:
                enqueued = max(0, int(enqueued_raw))
            except ValueError:
                enqueued = None
        evaluate_plan = _evaluate_plan_for_topic(rt, topic=topic, journal_codes=_selected_codes)
        context = _base_context(request, rt, active_nav="topics")
        context.update(
            {
                "topic": topic,
                "stats": stats,
                "matched_journals": matched_journals,
                "papers": items,
                "total": total,
                "page": page,
                "total_pages": total_pages,
                "sort": sort,
                "recommended": recommended,
                "notice": notice,
                "evaluated": evaluated,
                "enqueued": enqueued,
                "evaluate_plan": evaluate_plan,
                "ai_configured": rt.ai.configured if rt.ai else False,
                "auto_enabled": bool(rt.settings.ai_auto_enabled),
            }
        )
        return templates.TemplateResponse(request, "topic_detail.html", context)


@router.get("/topics/{topic_id}/edit", response_class=HTMLResponse)
def topic_edit(request: Request, topic_id: int) -> HTMLResponse:
    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        topic = rt.topics.get_topic_with_details(session, topic_id)
        if topic is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        form_data = {
            "name": topic.name,
            "description": topic.description,
            "include_keywords": "\n".join(topic.include_keywords_json or []),
            "exclude_keywords": "\n".join(topic.exclude_keywords_json or []),
            "push_threshold": topic.push_threshold,
            "is_active": topic.is_active,
            "selected_journals": [tj.journal_id for tj in topic.journals],
        }
        # The template compares journal codes; convert ids -> codes.
        codes = [
            j.code for j in list_journals(session)
            if j.id in set(form_data["selected_journals"])
        ]
        form_data["selected_journals"] = codes
    plan, _preview_error = _build_preview(rt, topic_id=topic_id, form_data=form_data)
    return templates.TemplateResponse(
        request, "topic_form.html",
        _form_context(
            request,
            rt,
            topic=topic,
            form_data=form_data,
            preview=plan.as_dict() if plan is not None else None,
            preview_error=None,
        ),
    )


@router.post("/topics/{topic_id}")
def topic_update(
    request: Request,
    topic_id: int,
    name: str = Form(default=""),
    description: str = Form(default=""),
    include_keywords: str = Form(default=""),
    exclude_keywords: str = Form(default=""),
    push_threshold: int = Form(default=80),
    is_active: bool = Form(default=False),
    journal_codes: list[str] = Form(default=[]),
    evaluate: str = Form(default=""),
) -> Any:
    rt = _rt(request)
    assert rt.topics is not None
    try:
        rt.topics.update_topic(
            topic_id,
            name=name,
            description=description,
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
            push_threshold=push_threshold,
            is_active=is_active,
            journal_codes=journal_codes,
        )
    except TopicValidationError as exc:
        topic = _load_topic(rt, topic_id)
        form_data = _topic_form_data(
            name=name,
            description=description,
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
            push_threshold=push_threshold,
            is_active=is_active,
            journal_codes=journal_codes,
        )
        return templates.TemplateResponse(
            request, "topic_form.html",
            _form_context(request, rt, topic=topic, form_data=form_data, error=str(exc)),
            status_code=422,
        )

    # Saving only rebuilds keyword matches / invalidates stale caches as needed.
    # No implicit AI enqueue: only the explicit "保存并评估" button sends evaluate=1.
    eval_summary = _maybe_evaluate(rt, evaluate)
    params: dict[str, str] = {"notice": "saved"}
    if eval_summary is not None:
        params["evaluated"] = "1"
        params["enqueued"] = str(int(eval_summary.get("enqueued", 0) or 0))
    return RedirectResponse(url=f"/topics/{topic_id}?{urlencode(params)}", status_code=303)


@router.post("/topics/{topic_id}/toggle")
def topic_toggle(request: Request, topic_id: int) -> RedirectResponse:
    """Enable/pause a topic.  State only: never enqueues AI quick reviews."""

    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        topic = rt.topics.get_topic(session, topic_id)
        if topic is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        new_state = not topic.is_active
    rt.topics.update_topic(topic_id, is_active=new_state)
    return RedirectResponse(url=f"/topics/{topic_id}?notice={'resumed' if new_state else 'paused'}", status_code=303)


@router.post("/topics/{topic_id}/rebuild")
def topic_rebuild(request: Request, topic_id: int) -> RedirectResponse:
    """Re-run keyword matching only.  Never enqueues AI quick reviews."""

    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        if rt.topics.get_topic(session, topic_id) is None:
            raise HTTPException(status_code=404, detail="Topic not found")
    rt.topics.rebuild_matches(topic_id=topic_id)
    return RedirectResponse(url=f"/topics/{topic_id}?notice=rebuilt", status_code=303)


@router.post("/topics/{topic_id}/delete")
def topic_delete(request: Request, topic_id: int) -> RedirectResponse:
    rt = _rt(request)
    assert rt.topics is not None
    rt.topics.delete_topic(topic_id)
    return RedirectResponse(url="/topics", status_code=303)


@router.post("/actions/ai-enqueue")
def action_ai_enqueue(
    request: Request,
    next_url: str = Form(default="/usage"),
) -> RedirectResponse:
    """Explicit, user-initiated "evaluate pending papers" action (may spend money)."""

    rt = _rt(request)
    submitted = False
    enqueued = 0
    if rt.ai is not None and rt.ai.configured:
        try:
            summary = rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
            submitted = True
            if isinstance(summary, dict):
                enqueued = int(summary.get("enqueued", 0) or 0)
        except Exception:
            logger.exception("Manual AI enqueue failed")
    target = _safe_next(next_url, "/usage")
    if target != "/usage":
        # Returning to a topic page: surface an accurate notice about what happened.
        separator = "&" if "?" in target else "?"
        if submitted:
            target = f"{target}{separator}notice=evaluated&enqueued={enqueued}"
        else:
            target = f"{target}{separator}notice=eval_unavailable"
    return RedirectResponse(url=target, status_code=303)


@router.get("/usage", response_class=HTMLResponse, name="usage")
def usage_page(request: Request) -> HTMLResponse:
    rt = _rt(request)
    if rt.ai is None:
        raise HTTPException(status_code=503, detail="AI service unavailable")
    with rt.session() as session:
        usage = rt.ai.usage_summary()
        recent_calls = list(session.scalars(select(AICall).order_by(AICall.id.desc()).limit(25)).all())
        calls = []
        for call in recent_calls:
            calls.append(
                {
                    "id": call.id,
                    "paper_id": call.paper_id,
                    "kind": call.kind,
                    "kind_label": {"quick": "列表速判", "deep": "建模深读"}.get(call.kind, call.kind),
                    "status": call.status,
                    "model": call.model,
                    "prompt_tokens": call.prompt_tokens or 0,
                    "completion_tokens": call.completion_tokens or 0,
                    "cost_cny": round(call.estimated_cost_micros / 1_000_000, 4),
                    "error": call.error_code,
                    "created_at": _fmt_local(call.created_at, rt.settings.timezone),
                }
            )
        pending_total = 0
        if rt.topics is not None:
            from sqlalchemy import func

            from app.topics.models import TopicPaperMatch, TopicRelevance

            pending_total = int(
                session.scalar(
                    select(func.count(TopicPaperMatch.paper_id)).where(
                        ~TopicPaperMatch.paper_id.in_(select(TopicRelevance.paper_id))
                    )
                )
                or 0
            )
        context = _base_context(request, rt, active_nav="usage")
        context.update(
            {
                "usage": usage,
                "calls": calls,
                "ai_configured": rt.ai.configured,
                "ai_auto_enabled": rt.settings.ai_auto_enabled,
                "pending_approx": pending_total,
            }
        )
        return templates.TemplateResponse(request, "usage.html", context)
