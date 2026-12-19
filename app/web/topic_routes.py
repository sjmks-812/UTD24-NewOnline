from __future__ import annotations

import math
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.ai.errors import AIConfigError
from app.ai.models import AICall
from app.catalog.repository import list_journals
from app.core.timeutil import local_today
from app.papers.repository import list_papers
from app.runtime import Runtime
from app.topics.service import TopicValidationError
from app.web.routes import PAGE_SIZE, _base_context, _fmt_local, templates

router = APIRouter(include_in_schema=False)


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


def _safe_next(next_url: str, fallback: str = "/") -> str:
    candidate = (next_url or "").strip()
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return fallback


@router.post("/papers/{paper_id}/read")
def set_read(
    request: Request,
    paper_id: int,
    is_read: int = Form(default=1),
    next_url: str = Form(default="/"),
) -> RedirectResponse:
    rt = _rt(request)
    if rt.library is not None:
        rt.library.set_read(paper_id, bool(is_read))
    return RedirectResponse(url=_safe_next(next_url, f"/papers/{paper_id}"), status_code=303)


@router.post("/papers/{paper_id}/save")
def set_saved(
    request: Request,
    paper_id: int,
    is_saved: int = Form(default=1),
    next_url: str = Form(default="/"),
) -> RedirectResponse:
    rt = _rt(request)
    if rt.library is not None:
        rt.library.set_saved(paper_id, bool(is_saved))
    return RedirectResponse(url=_safe_next(next_url, f"/papers/{paper_id}"), status_code=303)


@router.post("/papers/{paper_id}/deep-read")
def request_deep_read(
    request: Request,
    paper_id: int,
) -> RedirectResponse:
    rt = _rt(request)
    try:
        if rt.ai is None:
            raise AIConfigError("AI 服务未初始化")
        job, created = rt.ai.enqueue_deep_read(paper_id)
    except AIConfigError:
        return RedirectResponse(url=f"/papers/{paper_id}?deep=nokey", status_code=303)
    return RedirectResponse(url=f"/papers/{paper_id}?deep=queued", status_code=303)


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


def _form_context(
    request: Request,
    rt: Runtime,
    *,
    topic: Any | None,
    form_data: dict[str, Any],
    error: str | None = None,
) -> dict[str, Any]:
    with rt.session() as session:
        journals = [j for j in list_journals(session) if j.is_tracked]
    context = _base_context(request, rt, active_nav="topics")
    context.update(
        {
            "topic": topic,
            "journals": journals,
            "form_data": form_data,
            "error": error,
            "selected_journals": set(form_data.get("selected_journals") or []),
            "is_edit": topic is not None,
        }
    )
    return context


@router.get("/topics/new", response_class=HTMLResponse)
def topic_new(request: Request) -> HTMLResponse:
    rt = _rt(request)
    form_data = {"name": "", "description": "", "include_keywords": "", "exclude_keywords": "", "push_threshold": 80, "is_active": True, "selected_journals": []}
    return templates.TemplateResponse(request, "topic_form.html", _form_context(request, rt, topic=None, form_data=form_data))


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
        form_data = {
            "name": name, "description": description, "include_keywords": include_keywords,
            "exclude_keywords": exclude_keywords, "push_threshold": push_threshold,
            "is_active": is_active, "selected_journals": journal_codes,
        }
        context = _form_context(request, rt, topic=None, form_data=form_data, error=str(exc))
        return templates.TemplateResponse(request, "topic_form.html", context, status_code=422)
    if rt.ai is not None:
        try:
            rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
        except Exception:
            pass
    return RedirectResponse(url=f"/topics/{topic.id}?created=1", status_code=303)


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
                "notice": request.query_params.get("notice"),
                "ai_configured": rt.ai.configured if rt.ai else False,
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
        return templates.TemplateResponse(
            request, "topic_form.html",
            _form_context(request, rt, topic=topic, form_data=form_data),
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
        with rt.session() as session:
            topic = rt.topics.get_topic(session, topic_id)
        form_data = {
            "name": name, "description": description, "include_keywords": include_keywords,
            "exclude_keywords": exclude_keywords, "push_threshold": push_threshold,
            "is_active": is_active, "selected_journals": journal_codes,
        }
        return templates.TemplateResponse(
            request, "topic_form.html",
            _form_context(request, rt, topic=topic, form_data=form_data, error=str(exc)),
            status_code=422,
        )
    if rt.ai is not None:
        try:
            rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
        except Exception:
            pass
    return RedirectResponse(url=f"/topics/{topic_id}?notice=saved", status_code=303)


@router.post("/topics/{topic_id}/toggle")
def topic_toggle(request: Request, topic_id: int) -> RedirectResponse:
    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        topic = rt.topics.get_topic(session, topic_id)
        if topic is None:
            raise HTTPException(status_code=404, detail="Topic not found")
        new_state = not topic.is_active
    rt.topics.update_topic(topic_id, is_active=new_state)
    if new_state and rt.ai is not None:
        try:
            rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
        except Exception:
            pass
    return RedirectResponse(url=f"/topics/{topic_id}?notice={'resumed' if new_state else 'paused'}", status_code=303)


@router.post("/topics/{topic_id}/rebuild")
def topic_rebuild(request: Request, topic_id: int) -> RedirectResponse:
    rt = _rt(request)
    assert rt.topics is not None
    with rt.session() as session:
        if rt.topics.get_topic(session, topic_id) is None:
            raise HTTPException(status_code=404, detail="Topic not found")
    rt.topics.rebuild_matches(topic_id=topic_id)
    if rt.ai is not None:
        try:
            rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
        except Exception:
            pass
    return RedirectResponse(url=f"/topics/{topic_id}?notice=rebuilt", status_code=303)


@router.post("/topics/{topic_id}/delete")
def topic_delete(request: Request, topic_id: int) -> RedirectResponse:
    rt = _rt(request)
    assert rt.topics is not None
    rt.topics.delete_topic(topic_id)
    return RedirectResponse(url="/topics", status_code=303)


@router.post("/actions/ai-enqueue")
def action_ai_enqueue(request: Request) -> RedirectResponse:
    rt = _rt(request)
    if rt.ai is not None:
        try:
            rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
        except Exception:
            pass
    return RedirectResponse(url="/usage", status_code=303)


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
