from __future__ import annotations

import csv
import io
import re
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from app.analytics.service import available_fields, build_overview
from app.catalog.repository import list_journals
from app.core.timeutil import local_today
from app.papers.repository import list_papers
from app.runtime import Runtime
from app.web.routes import _base_context, templates

router = APIRouter(include_in_schema=False)


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


def _parse_days(days: str, default: int = 90) -> tuple[int | None, str]:
    if days in {"", "all", "0"}:
        return None, "all"
    try:
        value = max(1, int(days))
    except ValueError:
        value = default
    return value, str(value)


@router.get("/analytics", response_class=HTMLResponse, name="analytics")
def analytics_page(
    request: Request,
    days: str = "90",
    journal: str = "",
    field: str = "",
) -> HTMLResponse:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    days_value, days_param = _parse_days(days, 90)
    selected_journal = journal.strip()
    selected_field = field.strip()
    with rt.session() as session:
        journals = [j for j in list_journals(session) if j.is_tracked]
        fields = available_fields(session)
        data = build_overview(
            session,
            today=today,
            days=days_value,
            journal_code=selected_journal or None,
            field=selected_field or None,
        )
    context = _base_context(request, rt, active_nav="analytics")
    context.update(
        {
            "data": data,
            "journals": journals,
            "fields": fields,
            "days_param": days_param,
            "selected_journal": selected_journal,
            "selected_field": selected_field,
            "today": today,
        }
    )
    return templates.TemplateResponse(request, "analytics.html", context)


def _filtered_for_export(
    rt: Runtime,
    *,
    journal: str,
    days: str,
    q: str,
    topic: str,
    unread: bool,
    read_only: bool,
    saved: bool,
    recommended: bool,
    include_non_research: bool,
) -> list:
    today = local_today(rt.settings.timezone)
    days_value, _ = _parse_days(days, 30)
    try:
        topic_id = int(topic) if topic else None
    except ValueError:
        topic_id = None
    with rt.session() as session:
        items, _total = list_papers(
            session,
            journal_code=journal.strip() or None,
            days=days_value,
            today=today,
            include_non_research=include_non_research,
            page=1,
            page_size=5000,
            q=q.strip() or None,
            unread_only=unread,
            read_only=read_only,
            saved_only=saved,
            topic_id=topic_id,
            recommended_only=recommended,
        )
        # Force-load everything templates/export need before the session closes.
        for paper in items:
            _ = paper.journal, list(paper.authors), paper.quick_read, paper.user_state, list(paper.relevance_rows)
        return items


def _relevance_text(paper: Any) -> str:
    rows = sorted(
        [r for r in paper.relevance_rows if r.topic is not None and r.topic.is_active],
        key=lambda r: -int(r.score),
    )
    return "; ".join(f"{r.topic.name}: {r.score}" for r in rows)


@router.get("/export/papers.csv", name="export_csv")
def export_csv(
    request: Request,
    journal: str = "",
    days: str = "30",
    q: str = "",
    topic: str = "",
    unread: bool = False,
    read_only: bool = False,
    saved: bool = False,
    recommended: bool = False,
    include_non_research: bool = False,
) -> Response:
    rt = _rt(request)
    items = _filtered_for_export(
        rt, journal=journal, days=days, q=q, topic=topic,
        unread=unread, read_only=read_only, saved=saved, recommended=recommended,
        include_non_research=include_non_research,
    )
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer)
    writer.writerow([
        "ID", "Title", "Authors", "Journal", "Journal Code", "Field", "Online Date",
        "Date Source", "Date Precision", "DOI", "URL", "Has Abstract", "Abstract",
        "AI TLDR", "AI Tags", "AI Method Tags", "Topic Relevance", "Read", "Saved",
    ])
    for p in items:
        quick = p.quick_read
        writer.writerow([
            p.id, p.title, "; ".join(a.display_name for a in p.authors),
            p.journal.name if p.journal else "", p.journal.code if p.journal else "",
            p.journal.field if p.journal else "", p.online_date.isoformat() if p.online_date else "",
            p.online_date_source or "", p.online_date_precision or "", p.doi or "", p.url or "",
            "yes" if p.has_abstract else "no", p.abstract or "",
            quick.tldr_zh if quick else "",
            "; ".join(quick.tags_json or []) if quick else "",
            "; ".join(quick.method_tags_json or []) if quick else "",
            _relevance_text(p),
            "yes" if (p.user_state and p.user_state.read_at) else "no",
            "yes" if (p.user_state and p.user_state.saved_at) else "no",
        ])
    filename = "utd24_papers.csv"
    return Response(
        content=buffer.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _bibtex_escape(text: str) -> str:
    return re.sub(r"(?<!\\)([{}])", r"\\\1", text or "")


def _cite_key(paper: Any) -> str:
    first = paper.authors[0].family_name if paper.authors and paper.authors[0].family_name else (
        paper.authors[0].display_name.split()[-1] if paper.authors and paper.authors[0].display_name.split() else "paper"
    )
    first = re.sub(r"[^A-Za-z0-9]", "", first) or "paper"
    year = paper.online_date.year if paper.online_date else (paper.print_date.year if paper.print_date else 0)
    return f"{first}{year}utd{paper.id}"


@router.get("/export/papers.bib", name="export_bibtex")
def export_bibtex(
    request: Request,
    journal: str = "",
    days: str = "30",
    q: str = "",
    topic: str = "",
    unread: bool = False,
    read_only: bool = False,
    saved: bool = False,
    recommended: bool = False,
    include_non_research: bool = False,
) -> Response:
    rt = _rt(request)
    items = _filtered_for_export(
        rt, journal=journal, days=days, q=q, topic=topic,
        unread=unread, read_only=read_only, saved=saved, recommended=recommended,
        include_non_research=include_non_research,
    )
    chunks: list[str] = []
    for p in items:
        authors = " and ".join(a.display_name for a in p.authors) or "Unknown"
        year = (p.online_date or p.print_date or p.first_seen_at).year if (p.online_date or p.print_date or p.first_seen_at) else 0
        fields = [
            f"  author = {{{_bibtex_escape(authors)}}}",
            f"  title = {{{_bibtex_escape(p.title)}}}",
            f"  journal = {{{_bibtex_escape(p.journal.name if p.journal else '')}}}",
            f"  year = {{{year}}}",
        ]
        if p.volume:
            fields.append(f"  volume = {{{_bibtex_escape(p.volume)}}}")
        if p.issue:
            fields.append(f"  number = {{{_bibtex_escape(p.issue)}}}")
        if p.pages:
            fields.append(f"  pages = {{{_bibtex_escape(p.pages)}}}")
        if p.doi:
            fields.append(f"  doi = {{{p.doi}}}")
        if p.url:
            fields.append(f"  url = {{{p.url}}}")
        if p.online_date:
            fields.append(f"  note = {{Online first: {p.online_date.isoformat()}}}")
        chunks.append(f"@article{{{_cite_key(p)},\n" + ",\n".join(fields) + "\n}")
    content = "\n\n".join(chunks) + ("\n" if chunks else "")
    return Response(
        content=content, media_type="application/x-bibtex; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="utd24_papers.bib"'},
    )
