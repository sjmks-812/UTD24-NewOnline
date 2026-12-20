"""F4 前端：建模速读原地生成 / 轮询 / 失败重试的 UI 测试。

覆盖：
  * 详情页初始 idle：data 属性、状态区 aria-live、错误区 hidden、表单回退、结果容器、静态资源引入；
  * 无 Key：显示“先配置 API Key”/设置链接，不渲染提交表单；
  * 有效缓存 + AI 速判：详情页内联 _deep_read_result.html（含“基于摘要”、unknowns/evidence、meta）；
  * queued / running / failed / done / 旧 ?deep=queued / ?deep=nokey 的初始模板状态；
  * _deep_read_result.html 作为 status.html 片段可独立渲染（含时区缺省与 HTML 转义）；
  * 静态 deep_read.js / deep_read.css 的关键逻辑与 reduced-motion 规则；
  * Node 可用时：运行内置的轻量 DOM 模拟，验证提交 → 轮询 → 原地渲染 / 失败重试 / 退避 / 暂停等行为。

全部使用假数据 / 模板直接渲染，不触发真实 AI。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ai.models import PaperDeepRead, PaperQuickRead
from app.ai.prompts import DEEP_PROMPT_VERSION, DEEP_TEMPLATE_CODE
from app.catalog.repository import get_journal_by_code
from app.core.timeutil import local_today, utcnow
from app.jobs.models import Job
from app.papers.models import Paper, PaperAuthor
from app.web.routes import templates as web_templates

ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "app" / "web" / "static" / "deep_read.js"
CSS_PATH = ROOT / "app" / "web" / "static" / "deep_read.css"

DEEP_RESULT = {
    "summary": "研究平台设计问题，给出面向战略卖家的最优机制。",
    "research_question": "平台如何设计机制以应对战略卖家？",
    "motivation": "现实中的平台治理与收益分配问题。",
    "method_model": "优化 / 机制设计（摘要提及 optimal mechanisms）。",
    "data_or_experiment": "摘要未提及。",
    "main_findings": "给出最优机制。",
    "contributions": "为平台设计提供机制设计视角。",
    "related_topics": "平台运营、定价、机制设计。",
    "unknowns_from_abstract": ["具体模型假设", "求解方法与数值实验"],
    "evidence_quotes": ["derive optimal mechanisms"],
}
DEEP_MODEL = "deepseek-chat"
DEEP_GENERATED_AT = datetime(2026, 12, 20, 1, 30, tzinfo=timezone.utc)  # Asia/Shanghai 09:30


# --------------------------------------------------------------------------- helpers
def _insert_paper(runtime, settings, *, code="mnsc", doi="10.1287/mnsc.2099.90001",
                  title="Platform Design with Strategic Sellers",
                  abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.") -> int:
    now = utcnow()
    with runtime.session() as session:
        journal = get_journal_by_code(session, code)
        assert journal is not None
        paper = Paper(
            dedupe_key=f"doi:{doi}", doi=doi, journal_id=journal.id, title=title, abstract=abstract,
            abstract_source="crossref", has_abstract=bool(abstract), item_type_raw="journal-article",
            is_research=True, online_date=local_today(settings.timezone) - timedelta(days=1),
            online_date_source="crossref:published-online", online_date_precision="day",
            url=f"https://doi.org/{doi}", first_seen_at=now, created_at=now, updated_at=now,
        )
        session.add(paper)
        session.flush()
        session.add(PaperAuthor(paper_id=paper.id, position=0, display_name="Alice Zhang"))
        session.add(PaperAuthor(paper_id=paper.id, position=1, display_name="Bob Li"))
        session.commit()
        return paper.id


def _seed_deep_read(runtime, paper_id: int, result: dict | None = None) -> PaperDeepRead:
    payload = dict(result or DEEP_RESULT)
    with runtime.session() as session:
        paper = session.get(Paper, paper_id)
        assert paper is not None
        input_hash = runtime.ai.deep_input_hash(paper)
        row = PaperDeepRead(
            paper_id=paper_id,
            template_code=DEEP_TEMPLATE_CODE,
            result_json=payload,
            input_hash=input_hash,
            model=DEEP_MODEL,
            prompt_version=DEEP_PROMPT_VERSION,
            generated_at=DEEP_GENERATED_AT,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


def _seed_quick_read(runtime, paper_id: int) -> None:
    with runtime.session() as session:
        paper = session.get(Paper, paper_id)
        assert paper is not None
        input_hash = runtime.ai.quick_input_hash(paper, [])
        session.add(
            PaperQuickRead(
                paper_id=paper_id,
                tldr_zh="文章研究平台与战略卖家的交互，并给出最优机制设计。",
                tags_json=["平台运营", "机制设计"],
                method_tags_json=["优化", "博弈/机制设计"],
                confidence="normal",
                input_quality="abstract",
                input_hash=input_hash,
                model="deepseek-chat",
                prompt_version="quick_v1",
                generated_at=DEEP_GENERATED_AT,
            )
        )
        session.commit()


def _tag(html: str, attr: str) -> str:
    """Return the first opening tag carrying the given attribute (exact attribute name)."""
    match = re.search(r"<[a-zA-Z][^>]*\s" + re.escape(attr) + r"(?=[\s=>])[^>]*>", html)
    assert match, f"missing tag with attribute {attr}"
    return match.group(0)


def _button(html: str) -> str:
    """Return the submit button's opening tag + inner text."""
    match = re.search(r"<button[^>]*\sdata-deep-submit(?=[\s=>])[^>]*>.*?</button>", html, re.S)
    assert match, "missing [data-deep-submit] button"
    return match.group(0)


def _is_hidden(tag: str) -> bool:
    """True when the opening tag carries the boolean `hidden` attribute (not aria-hidden)."""
    return re.search(r"\shidden(?=[\s>])", tag) is not None


def _status_text(html: str) -> str:
    """Return the server-rendered text of the aria-live status region."""
    match = re.search(r'data-deep-status[^>]*>(.*?)</span>', html, re.S)
    assert match, "missing [data-deep-status] region"
    return match.group(1)


def _section(html: str) -> str:
    match = re.search(r"<section[^>]*\bdata-deep-read\b[^>]*>", html)
    assert match, "missing [data-deep-read] section"
    return match.group(0)


def _data_state(html: str) -> str:
    match = re.search(r'data-state="([^"]*)"', _section(html))
    assert match
    return match.group(1)


def _fake_paper() -> SimpleNamespace:
    return SimpleNamespace(
        id=4242,
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.",
        abstract_source="crossref",
        doi=None,
        url=None,
        journal=SimpleNamespace(short_name="MS", name="Management Science", field="Management"),
        authors=[SimpleNamespace(display_name="Alice Zhang", affiliation_text="Tianjin University")],
        user_state=None,
        online_date=None,
        online_date_precision="day",
        online_date_source=None,
        volume=None,
        issue=None,
        pages=None,
        first_seen_at=None,
        item_type_raw="journal-article",
        is_research=True,
        sources=[],
        quick_read=None,
    )


def _render_detail(**overrides) -> str:
    """Render paper_detail.html directly via the app's Jinja env with explicit deep-read context."""
    context = {
        "paper": _fake_paper(),
        "deep_read": None,
        "deep_state": "idle",
        "deep_error": "",
        "deep_job_id": None,
        "deep_status": None,
        "ai_configured": True,
        "relevance_rows": [],
        "matched_topics": [],
        "tz": "Asia/Shanghai",
        "app_name": "UTD24 Radar",
        "app_version": "0.2.0",
        "active_nav": "papers",
        "request": None,
    }
    context.update(overrides)
    return web_templates.env.get_template("paper_detail.html").render(**context)


def _render_fragment(row, *, include_tz: bool = True) -> str:
    context = {"deep_read": row}
    if include_tz:
        context["tz"] = "Asia/Shanghai"
    return web_templates.env.get_template("_deep_read_result.html").render(**context)


# --------------------------------------------------------------------------- idle page
def test_detail_idle_page_exposes_contract_and_fallbacks(client, runtime, settings):
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings)
    resp = client.get(f"/papers/{paper_id}")
    assert resp.status_code == 200
    html = resp.text

    section = _section(html)
    assert f'data-status-url="/papers/{paper_id}/deep-read/status"' in section
    assert 'data-state="idle"' in section
    assert 'data-has-result="false"' in section
    assert 'data-paper-id="' + str(paper_id) + '"' in section
    assert 'data-ai-configured="true"' in section

    # layout: three layers + info boundary remain
    assert "摘要" in html and "AI 速判" in html and "结构化建模速读" in html
    assert "以上 AI 内容仅基于标题与摘要" in html

    # result container
    assert 'id="deep-read-panel"' in html
    assert 'data-deep-panel' in html

    # CTA copy mentions budget, native form fallback is intact
    assert "按需生成建模速读" in html
    assert "计入月度预算" in html
    form_tag = _tag(html, "data-deep-form")
    assert 'method="post"' in form_tag
    assert f'action="/papers/{paper_id}/deep-read"' in form_tag
    button = _button(html)
    assert "disabled" not in _tag(html, "data-deep-submit")
    assert "生成建模速读" in button

    # status region: role=status + aria-live=polite; empty in idle
    status_tag = _tag(html, "data-deep-status")
    assert 'role="status"' in status_tag and 'aria-live="polite"' in status_tag
    assert "正在生成" not in _status_text(html)

    # error region hidden in idle
    error_tag = _tag(html, "data-deep-error")
    assert _is_hidden(error_tag)
    assert "data-deep-error-settings" in _tag(html, "data-deep-error-settings")
    assert _is_hidden(_tag(html, "data-deep-error-settings"))

    # no result / no badge yet; spinner + refresh hidden
    assert 'data-deep-result' not in html
    assert "基于摘要" not in html
    assert 'data-deep-badge' not in html
    assert _is_hidden(_tag(html, "data-deep-spinner"))
    assert _is_hidden(_tag(html, "data-deep-refresh-link"))
    assert "data-deep-notice" not in html

    # deep_read.js/css included through head/scripts blocks
    assert '<link rel="stylesheet" href="/static/deep_read.css">' in html
    assert '<script src="/static/deep_read.js" defer></script>' in html
    # global app.js still present after our script block? base loads app.js before scripts block
    assert '/static/app.js' in html

    # no JSON endpoint hit needed: idle page must not embed server data blobs
    assert "__DEEP" not in html


def test_idle_without_api_key_shows_settings_link_only(client, runtime, settings):
    settings.llm_api_key = ""
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.90002")
    resp = client.get(f"/papers/{paper_id}")
    assert resp.status_code == 200
    html = resp.text
    assert 'data-ai-configured="false"' in _section(html)
    assert "先配置 API Key" in html
    assert 'href="/settings"' in _tag(html, "data-deep-settings-link")
    assert "data-deep-form" not in html
    assert "data-deep-submit" not in html
    assert "计入月度预算" in html


# --------------------------------------------------------------------------- cached result
def test_detail_inlines_cached_deep_read_and_quick_read(client, runtime, settings):
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.90003")
    _seed_quick_read(runtime, paper_id)
    _seed_deep_read(runtime, paper_id)

    resp = client.get(f"/papers/{paper_id}")
    assert resp.status_code == 200
    html = resp.text

    # AI quick read + inlined deep read both present
    assert "文章研究平台与战略卖家的交互，并给出最优机制设计。" in html
    assert "基于摘要 · 非全文精读" in html
    assert "deep-grid" in html
    for text in DEEP_RESULT.values():
        for item in (text if isinstance(text, list) else [text]):
            assert item in html, item

    # badge present (inside the partial) and marked data-deep-badge
    badge = _tag(html, "data-deep-badge")
    assert "coming-badge" in badge and not _is_hidden(badge)

    # meta line: model / prompt / local time / template
    assert f"模型：{DEEP_MODEL}" in html
    assert f"提示词 {DEEP_PROMPT_VERSION}" in html
    assert "2026-12-20 09:30" in html  # 01:30 UTC -> 09:30 Asia/Shanghai
    assert f"模板 {DEEP_TEMPLATE_CODE}" in html

    # state/panel reflect the cached result; CTA form is gone
    section = _section(html)
    assert 'data-state="done"' in section
    assert 'data-has-result="true"' in section
    assert "data-deep-form" not in html
    assert "按需生成建模速读" not in html
    assert _is_hidden(_tag(html, "data-deep-error"))
    assert "data-deep-notice" not in html


# --------------------------------------------------------------------------- state variants
def test_initial_state_queued_renders_busy_disabled():
    html = _render_detail(deep_state="queued", deep_job_id=77)
    assert _data_state(html) == "queued"
    assert 'data-has-result="false"' in _section(html)
    assert "aria-busy" in _section(html)
    assert "disabled" in _tag(html, "data-deep-submit")
    assert "正在生成建模速读…" in _button(html)
    assert "deep-cta is-busy" in html
    assert "data-deep-form" in html  # form still there for retry/fallback, button disabled
    assert not _is_hidden(_tag(html, "data-deep-spinner"))
    assert not _is_hidden(_tag(html, "data-deep-refresh-link"))
    assert "已加入队列" in _status_text(html)
    assert _is_hidden(_tag(html, "data-deep-error"))
    assert "data-deep-result" not in html


def test_initial_state_running_renders_generating():
    html = _render_detail(deep_state="running")
    assert _data_state(html) == "running"
    assert "disabled" in _tag(html, "data-deep-submit")
    assert "正在生成建模速读…" in _button(html)
    assert "正在生成建模速读…" in _status_text(html)
    assert not _is_hidden(_tag(html, "data-deep-spinner"))
    assert "data-deep-result" not in html


def test_initial_state_failed_shows_reason_and_retry_without_html_injection():
    evil_error = '<img src=x onerror="alert(1)"> 模型超时，请稍后重试'
    html = _render_detail(deep_state="failed", deep_error=evil_error)
    assert _data_state(html) == "failed"
    assert "disabled" not in _tag(html, "data-deep-submit")
    assert "重新生成建模速读" in _button(html)
    assert "deep-cta is-error" in html
    assert "data-deep-form" in html
    error_tag = _tag(html, "data-deep-error")
    assert not _is_hidden(error_tag)
    assert "role=\"alert\"" in error_tag
    # server-side error text is escaped, never raw markup
    assert "<img src=x onerror=" not in html
    assert "&lt;img src=x onerror=" in html
    assert "模型超时，请稍后重试" in html
    # not a key error -> settings link inside error box stays hidden
    assert _is_hidden(_tag(html, "data-deep-error-settings"))
    assert "生成失败" in _status_text(html)
    assert _is_hidden(_tag(html, "data-deep-spinner"))
    assert _is_hidden(_tag(html, "data-deep-refresh-link"))


def test_initial_state_failed_without_reason_uses_fallback_text():
    html = _render_detail(deep_state="failed", deep_error="")
    error_tag = _tag(html, "data-deep-error")
    assert not _is_hidden(error_tag)
    error_text = re.search(r"data-deep-error-text[^>]*>(.*?)</span>", html, re.S).group(1)
    assert "生成失败，可重试" in error_text
    assert "disabled" not in _tag(html, "data-deep-submit")


def test_initial_state_failed_nokey_shows_settings_link():
    html = _render_detail(deep_state="failed", deep_error="尚未配置模型 API Key，请先到设置填写", ai_configured=False)
    assert _data_state(html) == "failed"
    assert "先配置 API Key" in html
    assert "data-deep-form" not in html
    link = _tag(html, "data-deep-error-settings")
    assert not _is_hidden(link)


def test_legacy_deep_queued_when_state_idle_shows_notice_and_busy_button():
    html = _render_detail(deep_state="idle", deep_status="queued")
    section = _section(html)
    # data-state stays the literal deep_state for the JS to reconcile through the status API
    assert 'data-state="idle"' in section
    assert 'data-legacy-status="queued"' in section
    notice = _tag(html, "data-deep-notice")
    assert "notice-progress" in notice and not _is_hidden(notice)
    assert "建模速读已加入队列" in html
    assert "disabled" in _tag(html, "data-deep-submit")
    assert "正在生成建模速读…" in _button(html)
    assert not _is_hidden(_tag(html, "data-deep-spinner"))
    assert "已加入队列" in _status_text(html)


def test_legacy_deep_nokey_shows_no_key_notice_and_error():
    html = _render_detail(deep_state="idle", deep_status="nokey", ai_configured=False)
    section = _section(html)
    assert 'data-legacy-status="nokey"' in section
    assert "notice-warn" in _tag(html, "data-deep-notice")
    assert "尚未配置模型 API Key" in html
    assert "先配置 API Key" in html
    assert "data-deep-form" not in html
    assert not _is_hidden(_tag(html, "data-deep-error"))
    assert not _is_hidden(_tag(html, "data-deep-error-settings"))


def test_legacy_queued_is_ignored_when_result_already_exists():
    row = PaperDeepRead(
        paper_id=1, template_code=DEEP_TEMPLATE_CODE, result_json=DEEP_RESULT,
        input_hash="x" * 64, model=DEEP_MODEL, prompt_version=DEEP_PROMPT_VERSION,
        generated_at=DEEP_GENERATED_AT,
    )
    html = _render_detail(deep_read=row, deep_state="idle", deep_status="queued")
    # data-state keeps the literal server deep_state; data-has-result lets JS derive "done".
    assert 'data-has-result="true"' in _section(html)
    assert "data-deep-result" in html
    assert "data-deep-notice" not in html
    assert "按需生成建模速读" not in html
    assert "data-deep-form" not in html


def test_state_queued_is_overridden_when_deep_read_present():
    row = PaperDeepRead(
        paper_id=1, template_code=DEEP_TEMPLATE_CODE, result_json=DEEP_RESULT,
        input_hash="x" * 64, model=DEEP_MODEL, prompt_version=DEEP_PROMPT_VERSION,
        generated_at=DEEP_GENERATED_AT,
    )
    html = _render_detail(deep_read=row, deep_state="running")
    assert 'data-has-result="true"' in _section(html)
    assert "data-deep-result" in html
    assert "data-deep-form" not in html
    assert 'data-state="running"' in _section(html)  # literal deep_state attr; JS derives done from has-result


# --------------------------------------------------------------------------- fragment rendering
def test_result_partial_is_self_contained_for_status_html():
    row = PaperDeepRead(
        paper_id=1, template_code=DEEP_TEMPLATE_CODE, result_json=DEEP_RESULT,
        input_hash="x" * 64, model=DEEP_MODEL, prompt_version=DEEP_PROMPT_VERSION,
        generated_at=DEEP_GENERATED_AT,
    )
    fragment = _render_fragment(row, include_tz=True)
    assert fragment.strip().startswith("<div")
    assert "<!doctype" not in fragment.lower() and "<html" not in fragment.lower()
    assert "data-deep-result" in fragment
    assert "基于摘要 · 非全文精读" in fragment
    badge = _tag(fragment, "data-deep-badge")
    assert not _is_hidden(badge)
    assert 'class="deep-grid"' in fragment
    for label in ("一句话总结", "研究问题", "动机", "方法与模型", "数据 / 实验 / 求解", "主要发现", "主要贡献", "潜在关联主题"):
        assert label in fragment, label
    for item in DEEP_RESULT["unknowns_from_abstract"]:
        assert item in fragment
    assert "derive optimal mechanisms" in fragment
    assert f"模型：{DEEP_MODEL}" in fragment
    assert f"提示词 {DEEP_PROMPT_VERSION}" in fragment
    assert "2026-12-20 09:30" in fragment
    assert f"模板 {DEEP_TEMPLATE_CODE}" in fragment


def test_result_partial_works_without_tz_and_escapes_content():
    payload = dict(DEEP_RESULT)
    payload["summary"] = "<script>alert('x')</script> 总结"
    payload["evidence_quotes"] = ["<b>quote</b>"]
    row = PaperDeepRead(
        paper_id=1, template_code=DEEP_TEMPLATE_CODE, result_json=payload,
        input_hash="x" * 64, model=DEEP_MODEL, prompt_version=DEEP_PROMPT_VERSION,
        generated_at=DEEP_GENERATED_AT,
    )
    fragment = _render_fragment(row, include_tz=False)  # tz undefined -> template default
    assert "2026-12-20 09:30" in fragment
    assert "<script>alert('x')</script>" not in fragment
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in fragment
    assert "<b>quote</b>" not in fragment
    assert "&lt;b&gt;quote&lt;/b&gt;" in fragment


def test_result_partial_handles_empty_lists():
    payload = dict(DEEP_RESULT)
    payload["unknowns_from_abstract"] = []
    payload["evidence_quotes"] = []
    row = PaperDeepRead(
        paper_id=1, template_code=DEEP_TEMPLATE_CODE, result_json=payload,
        input_hash="x" * 64, model=DEEP_MODEL, prompt_version=DEEP_PROMPT_VERSION,
        generated_at=DEEP_GENERATED_AT,
    )
    fragment = _render_fragment(row)
    assert "摘要未说明，需读全文确认" in fragment
    assert "摘要原文依据" not in fragment
    assert "—" in fragment


# --------------------------------------------------------------------------- static assets
def test_static_deep_read_js_has_required_polling_logic(client):
    resp = client.get("/static/deep_read.js")
    assert resp.status_code == 200
    assert "javascript" in resp.headers.get("content-type", "")
    script = resp.text
    required = [
        "startPolling",
        ".fetch(url, opts)",
        "statusUrl",
        "failed",
        "重新生成建模速读",
        "data-deep-form",
        "data-deep-status",
        "data-deep-error-text",
        "data-deep-spinner",
        "data-status-url",
        "visibilitychange",
        "AbortController",
        "textContent",
        "panel.innerHTML = html",
        "HTMLFormElement.prototype.submit.call",
        "window.location.reload",
        "history.replaceState",
        "sessionStorage",
        "window.RadarUI",
        "POLL_INTERVAL_MS = 1500",
        "BACKOFF_MS = [1500, 3000, 5000, 10000]",
        "MAX_POLL_MS = 15 * 60 * 1000",
        "暂时无法获取进度，稍后会自动重试",
        "已生成并保存",
        "paper_not_found",
    ]
    for token in required:
        assert token in script, f"deep_read.js missing {token!r}"
    # error/message must not be interpolated as HTML: only the trusted `panel.innerHTML = html` remains in code
    code_only = re.sub(r"/\*.*?\*/", "", script, flags=re.S)
    assert code_only.count("innerHTML") == 1
    assert "panel.innerHTML = html" in code_only
    assert "error.innerHTML" not in code_only and "message.innerHTML" not in code_only


def test_static_deep_read_css_covers_states_and_reduced_motion(client):
    resp = client.get("/static/deep_read.css")
    assert resp.status_code == 200
    assert "text/css" in resp.headers.get("content-type", "")
    css = resp.text
    for token in (
        ".deep-cta.is-busy",
        ".deep-cta.is-error",
        ".deep-submit",
        ".deep-spinner",
        ".deep-status",
        ".deep-error",
        ".deep-error-text",
        ".deep-refresh-link",
        ".deep-result-head",
        "@keyframes deep-spin",
        "prefers-reduced-motion: reduce",
        "animation: none",
        "@media (max-width: 620px)",
    ):
        assert token in css, f"deep_read.css missing {token!r}"
    # must not override global button or toast styles
    assert ".btn {" not in css and "#toast" not in css and ".toast" not in css


def test_deep_read_js_syntax_is_valid():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    result = subprocess.run([node, "--check", str(JS_PATH)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


# --------------------------------------------------------------------------- integration (real routes + real Job rows)
def _seed_deep_job(runtime, paper_id: int, *, status="queued", attempts=0, last_error=None) -> int:
    """Insert a deep_read Job keyed exactly like the backend prefix lookup expects."""
    with runtime.session() as session:
        paper = session.get(Paper, paper_id)
        assert paper is not None
        input_hash = runtime.ai.deep_input_hash(paper)
        now = utcnow()
        job = Job(
            type="deep_read",
            payload_json={"paper_id": paper_id, "input_hash": input_hash},
            idempotency_key=f"deep:{paper_id}:{input_hash[:16]}",
            priority=50,
            status=status,
            attempts=attempts,
            max_attempts=2,
            available_at=now,
            last_error=last_error,
            created_at=now,
            started_at=now if status in {"running", "failed", "succeeded"} else None,
            finished_at=now if status in {"failed", "succeeded"} else None,
        )
        session.add(job)
        session.commit()
        return job.id


def _set_job_status(runtime, job_id: int, status: str, *, attempts: int | None = None) -> None:
    with runtime.session() as session:
        job = session.get(Job, job_id)
        assert job is not None
        job.status = status
        if attempts is not None:
            job.attempts = attempts
        job.finished_at = utcnow() if status in {"failed", "succeeded", "canceled"} else None
        session.commit()


def test_detail_page_reflects_real_job_states(client, runtime, settings):
    """GET /papers/{id} must expose the backend deep_state for queued/running/failed jobs."""
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.90004")

    idle = client.get(f"/papers/{paper_id}").text
    assert 'data-state="idle"' in _section(idle)
    assert _is_hidden(_tag(idle, "data-deep-error"))

    queued_job = _seed_deep_job(runtime, paper_id, status="queued")
    html = client.get(f"/papers/{paper_id}").text
    section = _section(html)
    assert 'data-state="queued"' in section
    assert f'data-job-id="{queued_job}"' in section
    assert "disabled" in _tag(html, "data-deep-submit")
    assert "正在生成建模速读…" in _button(html)
    assert not _is_hidden(_tag(html, "data-deep-spinner"))
    assert "data-deep-result" not in html
    payload = client.get(f"/papers/{paper_id}/deep-read/status").json()
    assert payload["ok"] is True and payload["state"] == "queued" and payload["job_id"] == queued_job
    assert "html" not in payload

    _set_job_status(runtime, queued_job, "running", attempts=1)
    html = client.get(f"/papers/{paper_id}").text
    assert 'data-state="running"' in _section(html)
    assert "disabled" in _tag(html, "data-deep-submit")
    status_text = _status_text(html)
    assert "正在生成建模速读…" in status_text
    payload = client.get(f"/papers/{paper_id}/deep-read/status").json()
    assert payload["state"] == "running" and payload["attempts"] == 1 and payload["job_id"] == queued_job

    with runtime.session() as session:
        job = session.get(Job, queued_job)
        job.status = "failed"
        job.last_error = "LLM timeout: upstream 504 while generating deep read"
        job.attempts = 2
        job.finished_at = utcnow()
        session.commit()
    html = client.get(f"/papers/{paper_id}").text
    assert 'data-state="failed"' in _section(html)
    assert "disabled" not in _tag(html, "data-deep-submit")
    assert "重新生成建模速读" in _button(html)
    assert not _is_hidden(_tag(html, "data-deep-error"))
    assert "LLM timeout: upstream 504" in html
    payload = client.get(f"/papers/{paper_id}/deep-read/status").json()
    assert payload["state"] == "failed" and payload["job_id"] == queued_job
    assert "LLM timeout: upstream 504" in payload["error"]


def test_deep_read_retry_creates_new_job_and_done_status_carries_rendered_html(client, runtime, settings):
    """Cross-check the agreed fetch contract: failed -> POST retry -> new job -> done html fragment."""
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.90005")
    old_job = _seed_deep_job(runtime, paper_id, status="failed", attempts=2, last_error="模型输出校验失败")
    headers = {"Accept": "application/json", "X-Requested-With": "fetch"}

    post = client.post(f"/papers/{paper_id}/deep-read", headers=headers)
    assert post.status_code == 200, post.text
    body = post.json()
    assert body["ok"] is True and body["state"] == "queued" and body["created"] is True
    new_job = body["job_id"]
    assert new_job != old_job
    assert "message" in body

    payload = client.get(f"/papers/{paper_id}/deep-read/status").json()
    assert payload["state"] == "queued" and payload["job_id"] == new_job
    html_page = client.get(f"/papers/{paper_id}").text
    assert 'data-state="queued"' in _section(html_page)
    assert f'data-job-id="{new_job}"' in _section(html_page)

    # The worker finishes: cache row exists + job succeeded -> done carries the shared partial.
    _seed_deep_read(runtime, paper_id)
    _set_job_status(runtime, new_job, "succeeded", attempts=1)
    payload = client.get(f"/papers/{paper_id}/deep-read/status").json()
    assert payload["ok"] is True and payload["state"] == "done" and payload["job_id"] == new_job
    fragment = payload["html"]
    assert isinstance(fragment, str) and "data-deep-result" in fragment
    assert "deep-grid" in fragment and "基于摘要 · 非全文精读" in fragment
    assert DEEP_RESULT["summary"] in fragment
    assert DEEP_RESULT["unknowns_from_abstract"][0] in fragment
    assert "derive optimal mechanisms" in fragment
    assert f"模型：{DEEP_MODEL}" in fragment and f"模板 {DEEP_TEMPLATE_CODE}" in fragment
    assert "2026-12-20 09:30" in fragment
    assert "<html" not in fragment.lower()

    # Detail page now inlines the same result and no longer offers the generate form.
    done_page = client.get(f"/papers/{paper_id}").text
    assert 'data-state="done"' in _section(done_page)
    assert "data-deep-result" in done_page
    assert "data-deep-form" not in done_page
    assert "基于摘要 · 非全文精读" in done_page


def test_deep_read_post_nokey_json_and_nojs_redirect_fallbacks(client, runtime, settings):
    """No key: JSON fetch gets 409 nokey; plain form POST still 303 -> ?deep=nokey page."""
    settings.llm_api_key = ""
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.90006")
    headers = {"Accept": "application/json", "X-Requested-With": "fetch"}
    resp = client.post(f"/papers/{paper_id}/deep-read", headers=headers)
    assert resp.status_code == 409
    body = resp.json()
    assert body["ok"] is False and body["error"] == "nokey"
    assert "API Key" in body["message"]

    fallback = client.post(f"/papers/{paper_id}/deep-read", follow_redirects=False)
    assert fallback.status_code == 303
    assert fallback.headers["location"] == f"/papers/{paper_id}?deep=nokey"
    page = client.get(fallback.headers["location"]).text
    assert "notice-warn" in _tag(page, "data-deep-notice")
    assert "尚未配置模型 API Key" in page
    assert "先配置 API Key" in page
    assert "data-deep-form" not in page

    # Missing paper: status endpoint returns 404 paper_not_found (JS stops polling on this code).
    missing = client.get("/papers/999999/deep-read/status")
    assert missing.status_code == 404 and missing.json()["error"] == "paper_not_found"
    missing_post = client.post("/papers/999999/deep-read", headers=headers)
    assert missing_post.status_code == 404 and missing_post.json()["error"] == "paper_not_found"


def test_deep_read_non_fetch_post_redirects_to_queued_and_page_shows_busy(client, runtime, settings):
    """Without JS the native form POST 303s to ?deep=queued; the refreshed page is already in queued state."""
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings, doi="10.1287/mnsc.2099.90007")
    resp = client.post(f"/papers/{paper_id}/deep-read", follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location == f"/papers/{paper_id}?deep=queued"
    page = client.get(location).text
    section = _section(page)
    assert 'data-state="queued"' in section
    assert 'data-legacy-status="queued"' in section
    assert "notice-progress" in _tag(page, "data-deep-notice")
    assert "disabled" in _tag(page, "data-deep-submit")
    assert "正在生成建模速读…" in _button(page)
    payload = client.get(f"/papers/{paper_id}/deep-read/status").json()
    assert payload["state"] == "queued"
    assert f'data-job-id="{payload["job_id"]}"' in section

# ===========================================================================
# Node-based behavioral test: run deep_read.js in a tiny fake DOM (no deps).
# The fake DOM mirrors the data attributes / labels rendered by paper_detail.html.
# Skipped automatically when `node` is not on PATH.
# ===========================================================================
_NODE_HARNESS = r"""
'use strict';
/* Lightweight behavioral harness for app/web/static/deep_read.js (no external deps). */
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const scriptPath = process.argv[2];
if (!scriptPath) {
  console.error('usage: node deep-ui-harness.cjs <path-to-deep_read.js>');
  process.exit(2);
}
const source = fs.readFileSync(scriptPath, 'utf8');

const DONE_HTML =
  '<div class="deep-result" data-deep-result><div class="deep-result-head">' +
  '<span class="coming-badge soft deep-result-badge" data-deep-badge>基于摘要 · 非全文精读</span>' +
  '</div><div class="deep-grid"><div class="deep-item"><p>研究结果内容</p></div></div></div>';

const failures = [];
function check(cond, msg) {
  if (cond) {
    console.log('ok - ' + msg);
  } else {
    failures.push(msg);
    console.error('FAIL - ' + msg);
  }
}

// ------------------------------------------------------------------ tiny fake DOM
class ClassList {
  constructor() {
    this.set = new Set();
  }
  add(...names) {
    names.forEach((n) => this.set.add(n));
  }
  remove(...names) {
    names.forEach((n) => this.set.delete(n));
  }
  contains(n) {
    return this.set.has(n);
  }
  toggle(n, force) {
    if (force === undefined) {
      if (this.set.has(n)) {
        this.set.delete(n);
        return false;
      }
      this.set.add(n);
      return true;
    }
    if (force) {
      this.set.add(n);
      return true;
    }
    this.set.delete(n);
    return false;
  }
}

class Element {
  constructor(tag, attrs) {
    this.tagName = String(tag).toUpperCase();
    this.attrs = {};
    this.children = [];
    this.parent = null;
    this.hidden = false;
    this.disabled = false;
    this.listeners = {};
    this._text = '';
    this._html = '';
    this.classList = new ClassList();
    this.attributes = this.attrs;
    const a = attrs || {};
    Object.keys(a).forEach((k) => this.setAttribute(k, a[k]));
  }
  setAttribute(name, value) {
    if (value === undefined || value === null) return;
    this.attrs[name] = String(value);
    if (name === 'hidden') this.hidden = true;
    if (name === 'disabled') this.disabled = true;
    if (name === 'class') this.classList.set = new Set(String(value).split(/\s+/).filter(Boolean));
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }
  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name);
  }
  removeAttribute(name) {
    delete this.attrs[name];
    if (name === 'hidden') this.hidden = false;
    if (name === 'disabled') this.disabled = false;
  }
  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) {
    this._text = String(v);
    this.children = [];
    this._html = '';
  }
  get innerHTML() {
    return this._html;
  }
  set innerHTML(v) {
    this._html = String(v);
    this._text = '';
    this.children = [];
    // Minimal re-parse: enough markers for querySelector checks used by deep_read.js.
    if (/data-deep-badge/.test(this._html)) {
      const badge = new Element('span', { class: 'coming-badge soft deep-result-badge', 'data-deep-badge': '' });
      badge.hidden = true; // require revealBadges() to make it visible
      badge._text = '基于摘要 · 非全文精读';
      this.appendChild(badge);
    }
    if (/class="deep-grid"/.test(this._html)) {
      this.appendChild(new Element('div', { class: 'deep-grid' }));
    }
  }
  querySelectorAll(selector) {
    const out = [];
    const parts = selector.trim().split(/\s+/);
    const walk = (node) => {
      for (const child of node.children) {
        if (matches(child, parts)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
  closest() {
    return null;
  }
}

function matchesSimple(el, sel) {
  let ok = true;
  const attrRe = /\[([^\]]+)\]/g;
  let m;
  while ((m = attrRe.exec(sel))) {
    const inner = m[1];
    const eq = inner.indexOf('=');
    if (eq === -1) {
      if (!el.hasAttribute(inner)) ok = false;
    } else {
      const name = inner.slice(0, eq);
      const val = inner.slice(eq + 1).replace(/^"|"$/g, '');
      if (el.getAttribute(name) !== val) ok = false;
    }
  }
  const rest = sel.replace(/\[[^\]]*\]/g, '');
  const idMatch = rest.match(/#([\w-]+)/);
  if (idMatch && el.getAttribute('id') !== idMatch[1]) ok = false;
  const classRe = /\.([\w-]+)/g;
  while ((m = classRe.exec(rest))) {
    if (!el.classList.contains(m[1])) ok = false;
  }
  const tagMatch = rest.match(/^([a-zA-Z][\w-]*)/);
  if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) ok = false;
  return ok;
}

function matches(el, parts) {
  if (!matchesSimple(el, parts[parts.length - 1])) return false;
  let cur = el.parent;
  for (let i = parts.length - 2; i >= 0; i -= 1) {
    while (cur && !matchesSimple(cur, parts[i])) cur = cur.parent;
    if (!cur) return false;
    cur = cur.parent;
  }
  return true;
}

function HTMLFormElement() {}
HTMLFormElement.prototype.submit = function () {
  nativeSubmits.push(this.getAttribute('action'));
};
let nativeSubmits = [];

function FakeFormData(form) {
  this.form = form;
}

// ------------------------------------------------------------------ page builder
function buildPage(opts) {
  const state = opts.state || 'idle';
  const legacy = opts.legacy || '';
  const aiConfigured = opts.aiConfigured !== false;
  const busy = ['queued', 'running'].includes(state) || (state === 'idle' && legacy === 'queued');
  const failed = state === 'failed';
  const errorVisible = failed || (state === 'idle' && legacy === 'nokey' && !aiConfigured);

  const docRoot = new Element('div', { id: 'doc-root' });
  const notice = new Element('div', { class: 'notice deep-legacy-notice', 'data-deep-notice': '' });
  notice.hidden = !(legacy === 'queued' || legacy === 'nokey');
  notice._text = 'legacy notice';
  if (legacy) docRoot.appendChild(notice);

  const section = new Element('section', {
    class: 'deep-read-block',
    'data-deep-read': '',
    'data-paper-id': '77',
    'data-status-url': '/papers/77/deep-read/status',
    'data-state': state,
    'data-has-result': 'false',
    'data-legacy-status': legacy,
    'data-ai-configured': String(aiConfigured),
  });
  if (busy) section.setAttribute('aria-busy', 'true');

  const head = new Element('div', { class: 'section-head-row' });
  head.appendChild(new Element('h2'));
  section.appendChild(head);

  const panel = new Element('div', { id: 'deep-read-panel', class: 'deep-read-panel', 'data-deep-panel': '' });
  let form = null;
  let button = null;
  if (state === 'done' && opts.html) {
    panel.innerHTML = opts.html;
    section.setAttribute('data-has-result', 'true');
  } else {
    const cta = new Element('div', {
      class: 'deep-cta' + (busy ? ' is-busy' : errorVisible ? ' is-error' : ''),
      'data-deep-cta': '',
    });
    const copy = new Element('div', { class: 'deep-cta-copy' });
    const h3 = new Element('h3');
    h3.textContent = failed ? '重新生成建模速读' : '按需生成建模速读';
    copy.appendChild(h3);
    copy.appendChild(new Element('p'));
    cta.appendChild(copy);
    const actions = new Element('div', { class: 'deep-cta-actions' });
    if (aiConfigured) {
      form = new Element('form', {
        method: 'post',
        action: '/papers/77/deep-read',
        class: 'inline-action',
        'data-deep-form': '',
      });
      button = new Element('button', { type: 'submit', class: 'btn btn-primary deep-submit', 'data-deep-submit': '' });
      if (busy) {
        button.disabled = true;
        button.setAttribute('disabled', 'disabled');
      }
      button.textContent = busy ? '正在生成建模速读…' : failed ? '重新生成建模速读' : '生成建模速读';
      form.appendChild(button);
      actions.appendChild(form);
    } else {
      const link = new Element('a', { class: 'btn btn-ghost deep-config-link', href: '/settings', 'data-deep-settings-link': '' });
      link.textContent = '先配置 API Key';
      actions.appendChild(link);
    }
    cta.appendChild(actions);
    panel.appendChild(cta);
  }
  section.appendChild(panel);

  const feedback = new Element('div', { class: 'deep-feedback', 'data-deep-feedback': '' });
  const statusRow = new Element('div', { class: 'deep-status-row' });
  const spinner = new Element('span', { class: 'deep-spinner', 'data-deep-spinner': '', 'aria-hidden': 'true' });
  spinner.hidden = !busy;
  const status = new Element('span', {
    class: 'deep-status',
    role: 'status',
    'aria-live': 'polite',
    'aria-atomic': 'true',
    'data-deep-status': '',
  });
  status.textContent = busy ? '已加入队列，正在等待生成…' : failed ? '生成失败，可重试' : '';
  const refresh = new Element('a', { class: 'deep-refresh-link', href: '/papers/77', 'data-deep-refresh-link': '' });
  refresh.hidden = !busy;
  statusRow.appendChild(spinner);
  statusRow.appendChild(status);
  statusRow.appendChild(refresh);
  feedback.appendChild(statusRow);

  const errorBox = new Element('div', { class: 'deep-error', 'data-deep-error': '', role: 'alert' });
  const errText = new Element('span', { class: 'deep-error-text', 'data-deep-error-text': '' });
  if (errorVisible) errText.textContent = failed ? opts.error || '生成失败，可重试' : '尚未配置模型 API Key，请先到设置填写后再生成。';
  const errSettings = new Element('a', { class: 'deep-error-settings', href: '/settings', 'data-deep-error-settings': '' });
  errSettings.hidden = !(legacy === 'nokey' && state === 'idle' && !aiConfigured);
  errorBox.appendChild(errText);
  errorBox.appendChild(errSettings);
  errorBox.hidden = !errorVisible;
  feedback.appendChild(errorBox);
  section.appendChild(feedback);

  docRoot.appendChild(section);
  return { docRoot, section, panel, form, button, spinner, status, refresh, errorBox, errText, errSettings, notice };
}

// ------------------------------------------------------------------ environment
function createEnv(opts) {
  opts = opts || {};
  const clock = opts.clock || { now: 1700000000000 };
  const storageMap = opts.storage || new Map();
  let nextTimerId = 1;
  const timers = new Map();
  const fetchLog = [];
  const handlers = [];
  const toastCalls = [];
  nativeSubmits = [];
  const docListeners = {};
  const historyCalls = [];
  const location = {
    href: 'http://test.local' + (opts.href || '/papers/77'),
    reloadCount: 0,
    reload() {
      location.reloadCount += 1;
      nativeSubmits.push('RELOAD');
    },
  };
  const history = {
    state: null,
    replaceState(state, title, url) {
      historyCalls.push(url);
      location.href = 'http://test.local' + url;
    },
  };
  const storage = {
    getItem(k) {
      return storageMap.has(k) ? storageMap.get(k) : null;
    },
    setItem(k, v) {
      storageMap.set(k, String(v));
    },
    removeItem(k) {
      storageMap.delete(k);
    },
  };
  const page = buildPage(opts);

  function fakeSetTimeout(fn, ms) {
    const id = nextTimerId++;
    timers.set(id, { fn, at: clock.now + Math.max(0, Number(ms) || 0) });
    return id;
  }
  function fakeClearTimeout(id) {
    timers.delete(id);
  }
  const document = {
    hidden: false,
    readyState: 'complete',
    addEventListener(type, fn) {
      if (!docListeners[type]) docListeners[type] = [];
      docListeners[type].push(fn);
    },
    querySelector(sel) {
      return page.docRoot.querySelector(sel);
    },
    querySelectorAll(sel) {
      return page.docRoot.querySelectorAll(sel);
    },
  };
  const window = {
    document,
    location,
    history,
    sessionStorage: storage,
    URL: URL,
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    RadarUI: opts.noRadarUI
      ? undefined
      : {
          showToast(message) {
            toastCalls.push(message);
          },
        },
    fetch(url, options) {
      fetchLog.push({ url, options: options || {}, method: (options && options.method) || 'GET' });
      const handler = handlers.shift();
      if (!handler) return Promise.reject(new Error('unexpected fetch: ' + url));
      return Promise.resolve().then(() => {
        const spec = typeof handler === 'function' ? handler(url, options) : handler;
        if (spec && spec.networkError) throw new Error('simulated network failure');
        if (spec && spec.throwError) throw new Error('simulated throw');
        const raw = typeof spec.raw === 'string' ? spec.raw : spec.body;
        const text = typeof raw === 'string' ? raw : raw === undefined ? '' : JSON.stringify(raw);
        return {
          status: spec.status,
          ok: spec.status >= 200 && spec.status < 300,
          headers: { get: () => 'application/json' },
          text: () => Promise.resolve(text),
        };
      });
    },
  };
  const sandbox = {
    window,
    document,
    HTMLFormElement,
    FormData: FakeFormData,
    AbortController: global.AbortController,
    Date: { now: () => clock.now },
    URL: URL,
    console,
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
  };
  vm.runInNewContext(source, sandbox, { filename: 'deep_read.js' });

  async function flush(rounds) {
    const n = rounds || 12;
    for (let i = 0; i < n; i += 1) await Promise.resolve();
    await new Promise((resolve) => setImmediate(resolve));
    for (let i = 0; i < n; i += 1) await Promise.resolve();
  }
  async function advance(ms) {
    const target = clock.now + ms;
    for (;;) {
      let due = null;
      for (const [id, t] of timers) {
        if (t.at <= target && (!due || t.at < due.t.at)) due = { id, t };
      }
      if (!due) break;
      timers.delete(due.id);
      clock.now = Math.max(clock.now, due.t.at);
      due.t.fn();
      await flush();
    }
    clock.now = target;
    await flush();
  }
  function pendingDelays() {
    return Array.from(timers.values())
      .map((t) => t.at - clock.now)
      .sort((a, b) => a - b);
  }
  function submit() {
    const ev = {
      target: page.form,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
    };
    (page.section.listeners.submit || []).forEach((fn) => fn(ev));
    return ev;
  }
  function visibility(hidden) {
    document.hidden = hidden;
    (docListeners.visibilitychange || []).forEach((fn) => fn({}));
  }
  return {
    page,
    clock,
    timers,
    fetchLog,
    handlers,
    toastCalls,
    historyCalls,
    location,
    document,
    window,
    storageMap,
    flush,
    advance,
    pendingDelays,
    submit,
    visibility,
    queue(...specs) {
      handlers.push(...specs);
    },
    nativeSubmits() {
      return nativeSubmits.slice();
    },
  };
}

const JSON_HEADERS = { Accept: 'application/json', 'X-Requested-With': 'fetch' };

// ================================================================== scenarios
async function scenarioSubmitToDone() {
  console.log('\n# scenario: idle submit -> queued -> running -> done (in-place render)');
  const env = createEnv({ state: 'idle' });
  env.queue(
    { status: 200, body: { ok: true, state: 'queued', job_id: 9, created: true, message: '已加入高优先级队列' } },
    { status: 200, body: { ok: true, state: 'running', job_id: 9, attempts: 1, max_attempts: 2, error: null, last_error: null } },
    { status: 200, body: { ok: true, state: 'done', job_id: 9, attempts: 1, html: DONE_HTML } }
  );
  const p = env.page;
  check(p.button.disabled === false, 'idle: submit button initially enabled');
  check(env.fetchLog.length === 0 && env.pendingDelays().length === 0, 'idle: no fetch/polling on load');

  const ev1 = env.submit();
  const ev2 = env.submit(); // double click while POST is in-flight -> ignored
  await env.flush();
  check(ev1.defaultPrevented && ev2.defaultPrevented, 'submit: native default prevented');
  check(env.fetchLog.length === 1, 'submit: exactly one POST even when double-clicked');
  const post = env.fetchLog[0];
  check(post.method === 'POST' && post.url === '/papers/77/deep-read', 'submit: POSTs the form action');
  check(post.options.credentials === 'same-origin', 'submit: credentials same-origin');
  check(post.options.headers.Accept === 'application/json' && post.options.headers['X-Requested-With'] === 'fetch', 'submit: JSON fetch headers');
  check(post.options.body instanceof FakeFormData, 'submit: sends FormData built from the form');
  check(p.button.disabled === true && p.button.textContent === '正在生成建模速读…', 'queued: button disabled with generating label');
  check(p.status.textContent === '已加入队列，排队中…', 'queued: status text');
  check(p.spinner.hidden === false && p.refresh.hidden === false, 'queued: spinner + refresh link visible');
  check(p.errorBox.hidden === true, 'queued: error box hidden');
  check(env.pendingDelays().length === 1 && env.pendingDelays()[0] === 0, 'queued: immediate first poll scheduled');

  await env.advance(0);
  check(env.fetchLog.length === 2, 'poll #1 issued');
  const get1 = env.fetchLog[1];
  check(get1.method === 'GET' && get1.url === '/papers/77/deep-read/status', 'poll: GETs data-status-url');
  check(get1.options.credentials === 'same-origin' && get1.options.cache === 'no-store', 'poll: same-origin + no-store');
  check(get1.options.headers.Accept === 'application/json', 'poll: Accept JSON');
  check(p.status.textContent === '正在生成建模速读…（第 1 次尝试）', 'running: status shows attempt count');
  check(p.button.disabled === true && p.button.textContent === '正在生成建模速读…', 'running: button stays disabled');
  check(env.pendingDelays().length === 1 && env.pendingDelays()[0] === 1500, 'running: next poll in 1500ms');

  await env.advance(1500);
  check(env.fetchLog.length === 3, 'poll #2 issued after 1500ms');
  check(p.panel.innerHTML === DONE_HTML, 'done: panel innerHTML replaced by server fragment');
  check(p.button === null || !p.section.querySelector('[data-deep-submit]'), 'done: CTA submit button removed with result');
  const badges = p.section.querySelectorAll('[data-deep-badge]');
  check(badges.length === 1 && badges[0].hidden === false, 'done: badge revealed (hidden=false)');
  check(p.section.querySelector('.deep-grid') !== null, 'done: deep-grid present in panel');
  check(p.status.textContent === '已生成并保存', 'done: success status text');
  check(p.spinner.hidden === true && p.refresh.hidden === true, 'done: spinner + refresh hidden');
  check(p.errorBox.hidden === true, 'done: error hidden');
  check(env.location.reloadCount === 0 && env.nativeSubmits().length === 0, 'done: no reload, no native submit');
  check(env.timers.size === 0, 'done: polling stopped');
  check(p.section.getAttribute('data-state') === 'done', 'done: data-state updated');
  check(p.section.getAttribute('data-has-result') === 'true', 'done: data-has-result updated');
  check(env.toastCalls.indexOf('建模速读已生成并保存') !== -1, 'done: success toast delegated to app.js RadarUI when available');
}

async function scenarioLegacyQueuedRecovery() {
  console.log('\n# scenario: legacy ?deep=queued refresh -> auto polling -> done');
  const env = createEnv({ state: 'idle', legacy: 'queued', href: '/papers/77?deep=queued&x=1' });
  env.queue({ status: 200, body: { ok: true, state: 'done', job_id: 5, attempts: 1, html: DONE_HTML } });
  const p = env.page;
  check(p.button.disabled === true && p.button.textContent === '正在生成建模速读…', 'legacy queued: initial busy button');
  check(p.status.textContent === '已加入队列，正在获取生成进度…', 'legacy queued: initial status');
  check(env.pendingDelays().length === 1 && env.pendingDelays()[0] === 0, 'legacy queued: starts polling immediately');
  await env.advance(0);
  check(env.fetchLog.length === 1, 'legacy queued: status API queried');
  check(p.panel.innerHTML === DONE_HTML, 'legacy queued: result rendered in place');
  check(p.notice.hidden === true, 'legacy queued: legacy notice hidden after JS takes over');
  check(env.location.href === 'http://test.local/papers/77?x=1', 'legacy queued: ?deep removed, other params kept');
  check(env.location.reloadCount === 0, 'legacy queued: no reload');
}

async function scenarioRunningRefreshAndFailureRetry() {
  console.log('\n# scenario: refresh while running -> failed (escaped error) -> retry -> done');
  const env = createEnv({ state: 'running' });
  env.queue(
    { status: 200, body: { ok: true, state: 'failed', job_id: 12, attempts: 2, error: '<img src=x onerror="alert(1)"> 模型超时', last_error: 'timeout' } },
    { status: 200, body: { ok: true, state: 'queued', job_id: 13, created: true, message: '已加入高优先级队列' } },
    { status: 200, body: { ok: true, state: 'done', job_id: 13, attempts: 1, html: DONE_HTML } }
  );
  const p = env.page;
  check(p.button.disabled === true, 'refresh running: button disabled before poll');
  await env.advance(0);
  check(p.errorBox.hidden === false, 'failed: error box visible');
  check(p.errText.textContent === '<img src=x onerror="alert(1)"> 模型超时', 'failed: reason written verbatim via textContent');
  check(p.errText.innerHTML === '', 'failed: reason NOT written as HTML (innerHTML untouched)');
  check(p.panel.innerHTML === '', 'failed: panel untouched by error string');
  check(p.errSettings.hidden === true, 'failed: settings link hidden for non-key error');
  check(p.button.disabled === false && p.button.textContent === '重新生成建模速读', 'failed: retry button enabled with retry label');
  check(p.status.textContent === '生成失败，可重试', 'failed: status text');
  check(p.spinner.hidden === true && p.refresh.hidden === true, 'failed: spinner + refresh hidden');
  check(p.section.getAttribute('data-state') === 'failed', 'failed: data-state set');
  check(env.timers.size === 0, 'failed: polling stopped');
  check(p.section.classList.contains('deep-cta') === false, 'sanity: section is not cta');

  const ev = env.submit();
  await env.flush();
  check(ev.defaultPrevented, 'retry: form submit intercepted again');
  check(env.fetchLog.length === 2 && env.fetchLog[1].method === 'POST', 'retry: POSTs the same form action again');
  check(p.errorBox.hidden === true, 'retry: old error hidden while queued');
  await env.advance(0);
  check(p.panel.innerHTML === DONE_HTML, 'retry: new job result rendered in place');
  check(p.status.textContent === '已生成并保存', 'retry: success status');
  check(env.location.reloadCount === 0, 'retry: no reload');
}

async function scenarioNokeyAndErrors() {
  console.log('\n# scenario: submit error handling (409 nokey / JSON failure / network fallback)');
  {
    const env = createEnv({ state: 'idle' });
    env.queue({ status: 409, body: { ok: false, error: 'nokey', message: '尚未配置模型 API Key，请先前往设置填写后再生成建模速读。' } });
    const p = env.page;
    env.submit();
    await env.flush();
    check(p.button.disabled === false && p.button.textContent === '生成建模速读', 'nokey: button restored to enabled idle label');
    check(p.errorBox.hidden === false, 'nokey: error box visible');
    check(p.errText.textContent === '尚未配置模型 API Key，请先到设置填写后再生成。', 'nokey: friendly no-key message');
    check(p.errSettings.hidden === false, 'nokey: settings link shown');
    check(p.status.textContent === '尚未配置模型 API Key', 'nokey: status text');
    check(env.pendingDelays().length === 0 && env.timers.size === 0, 'nokey: no polling scheduled');
    check(env.nativeSubmits().length === 0, 'nokey: no native submit fallback');
    check(p.spinner.hidden === true && p.refresh.hidden === true, 'nokey: spinner/refresh hidden');
  }
  {
    const env = createEnv({ state: 'idle' });
    env.queue({ status: 500, body: { ok: false, message: '模型服务暂时不可用，请稍后重试' } });
    const p = env.page;
    env.submit();
    await env.flush();
    check(p.errorBox.hidden === false && p.errText.textContent === '模型服务暂时不可用，请稍后重试', 'json error: server message shown as text');
    check(p.button.disabled === false && p.button.textContent === '生成建模速读', 'json error: button restored');
    check(p.status.textContent === '未能开始生成', 'json error: status text');
    check(env.timers.size === 0, 'json error: no polling');
    check(p.errSettings.hidden === true, 'json error: settings link hidden');
  }
  {
    const env = createEnv({ state: 'idle' });
    env.queue({ networkError: true });
    const p = env.page;
    env.submit();
    await env.flush();
    check(env.nativeSubmits().length === 1 && env.nativeSubmits()[0] === '/papers/77/deep-read', 'network error: falls back to native form submit');
    check(env.fetchLog.length === 1 && env.timers.size === 0, 'network error: no polling started');
    check(p.button.disabled === true, 'network error: button stays disabled during native navigation');
  }
  {
    const env = createEnv({ state: 'idle' });
    env.queue({ status: 200, raw: '<!doctype html><html><body>redirected page</body></html>' });
    env.submit();
    await env.flush();
    check(env.nativeSubmits().length === 1, 'non-JSON response: falls back to native form submit');
  }
  {
    const env = createEnv({ state: 'failed', error: '上次生成失败', legacy: 'queued' });
    env.queue({ status: 409, body: { ok: false, error: 'nokey', message: '尚未配置模型 API Key' } });
    const p = env.page;
    env.submit();
    await env.flush();
    check(p.button.disabled === false && p.button.textContent === '重新生成建模速读', 'retry nokey: button restored with retry label');
    check(p.errText.textContent === '尚未配置模型 API Key，请先到设置填写后再生成。', 'retry nokey: message');
    check(p.errSettings.hidden === false, 'retry nokey: settings link shown');
  }
}

async function scenarioPollFailuresBackoff() {
  console.log('\n# scenario: polling transient failures with capped backoff, then recovery');
  const env = createEnv({ state: 'idle' });
  env.queue(
    { status: 200, body: { ok: true, state: 'queued', job_id: 9, created: true } },
    { status: 503, raw: '<html>service unavailable</html>' },
    { status: 404, raw: 'not found' },
    { networkError: true },
    { status: 500, body: { ok: false, error: 'internal' } },
    { status: 200, body: { ok: true, state: 'done', job_id: 9, html: DONE_HTML } }
  );
  const p = env.page;
  env.submit();
  await env.flush();
  await env.advance(0); // 503
  check(p.errorBox.hidden === true, 'transient 503: job not marked failed');
  check(p.status.textContent === '暂时无法获取进度，稍后会自动重试…', 'transient 503: friendly retry status');
  check(p.spinner.hidden === false && p.refresh.hidden === false, 'transient 503: spinner/refresh still visible');
  check(JSON.stringify(env.pendingDelays()) === JSON.stringify([1500]), 'transient 503: retry after 1.5s');
  check(p.button.disabled === true, 'transient 503: button stays disabled');

  await env.advance(1499);
  check(env.fetchLog.length === 2, 'backoff: no poll before 1.5s elapsed');
  await env.advance(1); // 404 non-paper_not_found
  check(env.fetchLog.length === 3, 'backoff: 404 retried');
  check(p.status.textContent === '暂时无法获取进度，稍后会自动重试…', 'transient 404: same retry status');
  check(JSON.stringify(env.pendingDelays()) === JSON.stringify([3000]), 'backoff: next retry after 3s');

  await env.advance(3000); // network error
  check(env.fetchLog.length === 4, 'backoff: network error retried');
  check(JSON.stringify(env.pendingDelays()) === JSON.stringify([5000]), 'backoff: next retry after 5s');

  await env.advance(5000); // 500 JSON ok:false
  check(env.fetchLog.length === 5, 'backoff: 500 ok:false retried');
  check(JSON.stringify(env.pendingDelays()) === JSON.stringify([10000]), 'backoff: capped at 10s');

  await env.advance(10000); // done
  check(env.fetchLog.length === 6, 'backoff: final done poll issued');
  check(p.panel.innerHTML === DONE_HTML && p.status.textContent === '已生成并保存', 'backoff recovery: result rendered after transient failures');
  check(env.timers.size === 0, 'backoff recovery: polling stopped');
  check(env.location.reloadCount === 0, 'backoff recovery: no reload');
}

async function scenarioPaperGone() {
  console.log('\n# scenario: 404 paper_not_found stops polling');
  const env = createEnv({ state: 'idle' });
  env.queue(
    { status: 200, body: { ok: true, state: 'queued', job_id: 9, created: true } },
    { status: 404, body: { ok: false, error: 'paper_not_found', message: '论文不存在' } }
  );
  const p = env.page;
  env.submit();
  await env.flush();
  await env.advance(0);
  check(p.errorBox.hidden === false && p.errText.textContent === '论文不存在或已被删除，无法获取生成进度。', 'paper gone: clear unrecoverable error');
  check(p.button.disabled === false && p.button.textContent === '重新生成建模速读', 'paper gone: retry button restored');
  check(env.timers.size === 0, 'paper gone: polling stopped');
  const count = env.fetchLog.length;
  await env.advance(120000);
  check(env.fetchLog.length === count, 'paper gone: no further polling after 2 minutes');
}

async function scenarioVisibilityPause() {
  console.log('\n# scenario: visibility hidden pauses polling, visible checks immediately');
  const env = createEnv({ state: 'running' });
  env.queue(
    { status: 200, body: { ok: true, state: 'running', job_id: 9, attempts: 1 } },
    { status: 200, body: { ok: true, state: 'done', job_id: 9, attempts: 1, html: DONE_HTML } }
  );
  const p = env.page;
  env.document.hidden = true; // page loaded in a background tab
  await env.advance(0);
  check(env.fetchLog.length === 0, 'hidden: no status fetch while document.hidden');
  env.visibility(false); // becomes visible -> immediate check
  await env.flush();
  check(env.fetchLog.length === 1, 'visible: immediate status check');
  check(p.status.textContent === '正在生成建模速读…（第 1 次尝试）', 'visible: running status updated');
  check(JSON.stringify(env.pendingDelays()) === JSON.stringify([1500]), 'visible: next poll scheduled in 1.5s');

  env.visibility(true); // hide -> pending timer cleared
  check(env.timers.size === 0, 'hidden again: pending timer paused');
  await env.advance(10000);
  check(env.fetchLog.length === 1, 'hidden again: no polling during 10s hidden');
  env.visibility(false);
  await env.flush();
  check(env.fetchLog.length === 2, 'visible again: immediate check without waiting for timer');
  check(p.panel.innerHTML === DONE_HTML && p.status.textContent === '已生成并保存', 'visible again: done rendered');
  check(env.timers.size === 0, 'done after resume: polling stopped');
}

async function scenarioTimeout() {
  console.log('\n# scenario: hard stop after 15 minutes');
  const env = createEnv({ state: 'running' });
  env.queue(() => ({ status: 200, body: { ok: true, state: 'running', job_id: 9, attempts: 1 } }));
  env.queue(() => ({ status: 200, body: { ok: true, state: 'running', job_id: 9, attempts: 1 } }));
  const p = env.page;
  await env.advance(0);
  check(env.fetchLog.length === 1, 'timeout: first poll done');
  env.clock.now += 15 * 60 * 1000 + 1; // jump past the 15 minute cap
  await env.advance(1500);
  check(p.status.textContent === '生成耗时较长，已暂停自动刷新，请稍后刷新本页查看结果。', 'timeout: user told to refresh');
  check(p.spinner.hidden === true && p.refresh.hidden === false, 'timeout: spinner hidden, refresh link visible');
  check(env.timers.size === 0, 'timeout: no more timers scheduled');
  const count = env.fetchLog.length;
  env.visibility(true);
  env.visibility(false);
  await env.flush();
  await env.advance(60000);
  check(env.fetchLog.length === count, 'timeout: no further polling even after visibility changes/1min');
}

async function scenarioCachedPostDoneAndDoneWithoutHtml() {
  console.log('\n# scenario: POST returns cached done+html; POST done w/o html polls; done w/o html reloads (guarded)');
  {
    const env = createEnv({ state: 'idle', noRadarUI: true });
    env.queue({ status: 200, body: { ok: true, state: 'done', job_id: 3, created: false, message: '已有有效缓存', html: DONE_HTML } });
    const p = env.page;
    env.submit();
    await env.flush();
    check(env.fetchLog.length === 1, 'cached POST: no status poll needed');
    check(p.panel.innerHTML === DONE_HTML && p.status.textContent === '已生成并保存', 'cached POST: rendered immediately');
    check(env.timers.size === 0 && env.location.reloadCount === 0, 'cached POST: no polling/reload');
    check(env.toastCalls.length === 0, 'cached POST: works without RadarUI (status area only)');
  }
  {
    const env = createEnv({ state: 'idle' });
    env.queue(
      { status: 200, body: { ok: true, state: 'done', job_id: 3, created: false } },
      { status: 200, body: { ok: true, state: 'done', job_id: 3, html: DONE_HTML } }
    );
    env.submit();
    await env.flush();
    check(env.fetchLog.length === 1 && env.pendingDelays().length === 1 && env.pendingDelays()[0] === 0, 'POST done w/o html: immediate status poll scheduled');
    await env.advance(0);
    check(env.page.panel.innerHTML === DONE_HTML && env.page.status.textContent === '已生成并保存', 'POST done w/o html: result fetched via status');
    check(env.timers.size === 0, 'POST done w/o html: polling stopped after done');
  }
  {
    const storage = new Map();
    const clock = { now: 1700000000000 };
    const env1 = createEnv({ state: 'running', storage, clock });
    env1.queue({ status: 200, body: { ok: true, state: 'done', job_id: 3 } }); // no html
    await env1.advance(0);
    check(env1.location.reloadCount === 1, 'done w/o html: reload fallback fires once');
    check(env1.timers.size === 0, 'done w/o html: polling stopped');

    const env2 = createEnv({ state: 'running', storage, clock });
    env2.queue({ status: 200, body: { ok: true, state: 'done', job_id: 3 } }); // still no html
    await env2.advance(0);
    check(env2.location.reloadCount === 0, 'done w/o html: reload guard prevents infinite loop');
    check(env2.page.status.textContent === '已生成，但结果未能加载，请刷新本页查看。', 'done w/o html: fallback message shown');
    check(env2.page.refresh.hidden === false, 'done w/o html: refresh link visible');
  }
}

async function scenarioIdleAfterPollAndRefreshDone() {
  console.log('\n# scenario: status idle after poll; refresh with server-rendered done does not poll');
  {
    const env = createEnv({ state: 'running' });
    env.queue({ status: 200, body: { ok: true, state: 'idle', job_id: null, attempts: 0, error: null } });
    const p = env.page;
    await env.advance(0);
    check(p.button.disabled === false && p.button.textContent === '生成建模速读', 'idle after poll: button re-enabled');
    check(p.status.textContent === '尚未开始生成，可点击按钮重试。', 'idle after poll: retry hint');
    check(p.section.getAttribute('data-state') === 'idle' && env.timers.size === 0, 'idle after poll: state reset, polling stopped');
    check(p.spinner.hidden === true && p.refresh.hidden === true, 'idle after poll: spinner/refresh hidden');
  }
  {
    const env = createEnv({ state: 'done', html: DONE_HTML, href: '/papers/77?deep=queued' });
    check(env.fetchLog.length === 0 && env.timers.size === 0, 'refresh done: no polling on load');
    check(env.page.notice.hidden === true, 'refresh done: stale legacy notice hidden');
    check(env.location.href === 'http://test.local/papers/77', 'refresh done: ?deep cleaned from URL');
  }
}

async function scenarioLegacyNokey() {
  console.log('\n# scenario: legacy ?deep=nokey without key stays static (no polling)');
  const env = createEnv({ state: 'idle', legacy: 'nokey', aiConfigured: false, error: '尚未配置模型 API Key' });
  const p = env.page;
  check(env.fetchLog.length === 0 && env.timers.size === 0, 'legacy nokey: no polling on load');
  check(p.errorBox.hidden === false && p.errSettings.hidden === false, 'legacy nokey: error + settings link visible');
  check(p.section.getAttribute('data-state') === 'idle', 'legacy nokey: state stays idle');
}

async function main() {
  await scenarioSubmitToDone();
  await scenarioLegacyQueuedRecovery();
  await scenarioRunningRefreshAndFailureRetry();
  await scenarioNokeyAndErrors();
  await scenarioPollFailuresBackoff();
  await scenarioPaperGone();
  await scenarioVisibilityPause();
  await scenarioTimeout();
  await scenarioCachedPostDoneAndDoneWithoutHtml();
  await scenarioIdleAfterPollAndRefreshDone();
  await scenarioLegacyNokey();

  console.log('\n==============================================');
  if (failures.length) {
    console.error(failures.length + ' check(s) failed:');
    failures.forEach((f) => console.error(' - ' + f));
    process.exit(1);
  }
  console.log('ALL CHECKS PASSED');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def test_deep_read_js_behavior_with_fake_dom(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    harness_path = tmp_path / "deep_read_harness.cjs"
    harness_path.write_text(_NODE_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [node, str(harness_path), str(JS_PATH)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stdout[-6000:] + "\n" + result.stderr[-6000:]
    assert "ALL CHECKS PASSED" in result.stdout
    assert "FAIL -" not in result.stdout
