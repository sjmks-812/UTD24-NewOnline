from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.env_store import EDITABLE_SETTINGS, mask_secret, save_settings
from app.core.timeutil import local_today
from app.digest.service import latest_completed_week
from app.jobs.dispatch import enqueue_weekly_digest
from app.papers.repository import get_feed_stats
from app.runtime import Runtime
from app.web.routes import _base_context, _fmt_local, templates

router = APIRouter(include_in_schema=False)

SECRET_FIELDS = {"llm_api_key", "email_smtp_password"}
CHECKBOX_FIELDS = {"ai_auto_enabled", "llm_thinking_enabled", "digest_enabled"}
ADVANCED_LLM_FIELDS = {
    "llm_input_price_per_million_cny",
    "llm_output_price_per_million_cny",
    "llm_thinking_enabled",
}
DAY_CHOICES = [("mon", "周一"), ("tue", "周二"), ("wed", "周三"), ("thu", "周四"), ("fri", "周五"), ("sat", "周六"), ("sun", "周日")]

# Quick-fill presets for the AI card. They only fill editable form fields
# (base URL, model, prices); any other OpenAI-compatible endpoint can be typed
# in directly via "自定义". Prices are reference values and may change.
LLM_PROVIDER_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "key": "deepseek",
        "label": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "input_price": "2.16",
        "output_price": "8.64",
        "thinking": True,
    },
    {
        "key": "openai",
        "label": "OpenAI 官方",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "input_price": "1.08",
        "output_price": "4.32",
        "thinking": False,
    },
    {
        "key": "qwen",
        "label": "通义千问（阿里云百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "input_price": "0.8",
        "output_price": "2",
        "thinking": False,
    },
    {
        "key": "kimi",
        "label": "月之暗面 Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "input_price": "2",
        "output_price": "10",
        "thinking": False,
    },
    {
        "key": "siliconflow",
        "label": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3",
        "input_price": "2",
        "output_price": "8",
        "thinking": False,
    },
    {
        "key": "openrouter",
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "input_price": "1.08",
        "output_price": "4.32",
        "thinking": False,
    },
    {
        "key": "ollama",
        "label": "本地 Ollama（OpenAI 兼容）",
        "base_url": "http://localhost:11434/v1",
        "model": "qwen2.5:7b",
        "input_price": "0",
        "output_price": "0",
        "thinking": False,
    },
    {
        "key": "custom",
        "label": "自定义（OpenAI 兼容）",
        "base_url": "",
        "model": "",
        "input_price": "",
        "output_price": "",
        "thinking": False,
    },
)


def _detect_llm_preset(base_url: str) -> str:
    """Match a saved base URL to a quick-fill preset; unknown endpoints are custom."""
    raw = (base_url or "").strip()
    if not raw:
        return "custom"
    try:
        parts = urlsplit(raw if "://" in raw else "//" + raw)
    except ValueError:
        return "custom"
    host = (parts.hostname or "").lower()
    candidate = raw.rstrip("/").lower()
    for preset in LLM_PROVIDER_PRESETS:
        preset_base = str(preset["base_url"]).strip().rstrip("/").lower()
        if not preset_base:
            continue
        preset_host = (urlsplit(preset_base).hostname or "").lower()
        if candidate == preset_base or (host and host == preset_host):
            return str(preset["key"])
    return "custom"


# Each editable card owns one group of settings. A form only ever submits (and the
# server only ever applies) the fields belonging to its own group.
SETTING_GROUPS: dict[str, tuple[str, ...]] = {
    "llm": (
        "llm_api_key",
        "llm_monthly_budget_cny",
        "ai_auto_enabled",
        "llm_model",
        "llm_base_url",
        "llm_input_price_per_million_cny",
        "llm_output_price_per_million_cny",
        "llm_thinking_enabled",
    ),
    "email": (
        "email_smtp_host",
        "email_smtp_port",
        "email_smtp_security",
        "email_smtp_username",
        "email_smtp_password",
        "email_from",
        "email_to",
        "digest_enabled",
        "weekly_digest_day",
        "weekly_digest_hour",
        "weekly_digest_minute",
    ),
    "schedule": ("daily_ingest_hour", "daily_ingest_minute"),
}
FIELD_GROUP: dict[str, str] = {
    field: section for section, fields in SETTING_GROUPS.items() for field in fields
}


def _rt(request: Request) -> Runtime:
    return request.app.state.runtime


def _safe_next(next_url: str, fallback: str = "/settings") -> str:
    candidate = (next_url or "").strip()
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return fallback


def _with_notice(url: str, notice: str, **extra: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query["notice"] = notice
    query.update({k: v for k, v in extra.items() if v})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _truthy(raw: Any) -> bool:
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _resolve_section(form: Any, present_fields: list[str]) -> str:
    """Pick the card being saved: explicit hidden section, else infer from keys.

    Returns "" when nothing groupable was submitted and "all" for a legacy
    single-form POST that spans several groups (kept for backwards compatibility).
    """
    explicit = str(form.get("section") or "").strip().lower()
    if explicit in SETTING_GROUPS:
        return explicit
    groups = {FIELD_GROUP[field] for field in present_fields if field in FIELD_GROUP}
    if len(groups) == 1:
        return next(iter(groups))
    if len(groups) > 1:
        return "all"
    return ""


def _saved_redirect(next_url: str, section: str | None) -> str:
    """Keep next_url semantics; only /settings gets the section query + anchor."""
    parts = urlsplit(next_url)
    if parts.path == "/settings":
        base = urlunsplit(("", "", "/settings", parts.query, ""))
        url = _with_notice(base, "saved", section=section or "")
        return f"{url}#{section}" if section else url
    return _with_notice(next_url, "saved")


def _email_redirect(notice: str, reason: str | None = None) -> str:
    url = _with_notice("/settings", notice, reason=reason or "", section="email")
    return f"{url}#email"


def _display_values(settings: Any, submitted: dict[str, str] | None = None) -> dict[str, Any]:
    """Values rendered back into the forms; failed saves keep the user's input."""
    values: dict[str, Any] = {}
    for field in sorted(EDITABLE_SETTINGS):
        current = getattr(settings, field)
        if submitted is not None and field in submitted:
            raw = submitted[field]
            if field in SECRET_FIELDS:
                values[field] = ""  # secrets are never echoed back, even after an error
            elif field in CHECKBOX_FIELDS:
                values[field] = _truthy(raw)
            else:
                values[field] = raw
        elif field in SECRET_FIELDS:
            values[field] = ""  # keep secrets out of the render context entirely
        else:
            values[field] = current
    return values


def _validate_updates(updates: dict[str, str]) -> list[tuple[str, str]]:
    """Return (field, message) errors so each message lands in its own card."""
    errors: list[tuple[str, str]] = []
    if "email_smtp_host" in updates:
        host = str(updates["email_smtp_host"]).strip().lower()
        if host and (
            "@" in host
            or "://" in host
            or any(ch.isspace() for ch in host)
            or host in {"qq.com", "163.com", "126.com", "gmail.com", "outlook.com", "hotmail.com", "sina.com"}
        ):
            errors.append(
                (
                    "email_smtp_host",
                    "SMTP 主机要填邮件服务器地址（QQ 邮箱为 smtp.qq.com），不是邮箱账号本身；"
                    "邮箱账号填在“SMTP 用户名”",
                )
            )
    if "llm_model" in updates and not str(updates["llm_model"]).strip():
        errors.append(("llm_model", "模型名称不能为空，请填写服务商提供的模型 ID（如 deepseek-flash、gpt-4o-mini）"))
    if "llm_base_url" in updates and not str(updates["llm_base_url"]).strip().startswith(("http://", "https://")):
        errors.append(("llm_base_url", "模型 API 地址（Base URL）需要以 http:// 或 https:// 开头"))
    for field in ("llm_monthly_budget_cny", "llm_input_price_per_million_cny", "llm_output_price_per_million_cny"):
        if field not in updates:
            continue
        try:
            value = float(updates[field])
        except (TypeError, ValueError):
            errors.append((field, "数字字段格式不正确"))
            continue
        if value < 0:
            errors.append((field, "月度预算不能为负" if field == "llm_monthly_budget_cny" else "模型单价不能为负"))
    if "email_smtp_port" in updates:
        try:
            port = int(updates["email_smtp_port"])
            if not 1 <= port <= 65535:
                errors.append(("email_smtp_port", "SMTP 端口需在 1–65535 之间"))
        except (TypeError, ValueError):
            errors.append(("email_smtp_port", "数字字段格式不正确"))
    for field, label, low, high in (
        ("daily_ingest_hour", "每日抓取小时", 0, 23),
        ("daily_ingest_minute", "每日抓取分钟", 0, 59),
        ("weekly_digest_hour", "周报小时", 0, 23),
        ("weekly_digest_minute", "周报分钟", 0, 59),
    ):
        if field not in updates:
            continue
        try:
            value = int(updates[field])
        except (TypeError, ValueError):
            errors.append((field, "数字字段格式不正确"))
            continue
        if not low <= value <= high:
            errors.append((field, f"{label}需在 {low}–{high} 之间"))
    if "weekly_digest_day" in updates and updates["weekly_digest_day"] not in {d[0] for d in DAY_CHOICES}:
        errors.append(("weekly_digest_day", "周报星期取值不正确"))
    if "email_smtp_security" in updates and updates["email_smtp_security"] not in {"ssl", "starttls", "none"}:
        errors.append(("email_smtp_security", "SMTP 安全方式取值不正确"))
    return errors


NOTICE_TEXT = {
    "saved": ("ok", "设置已保存", "修改已在本机生效，无需重启；相关定时任务会自动同步。"),
    "email_ok": ("ok", "测试邮件已发送", "请检查收件箱（也留意垃圾邮件）。"),
    "email_fail": ("warn", "测试邮件发送失败", "请检查 SMTP 主机、端口、安全方式、账号授权码与收件人。"),
    "digest_queued": ("ok", "周报任务已入队", "后台会生成并尝试发送；可在下方“周报”查看结果。"),
    "resent": ("ok", "周报重发已完成", "请查看发送时间与状态。"),
    "resend_failed": ("warn", "周报重发失败", "请检查 SMTP 配置或下方错误信息。"),
}


def _settings_context(
    request: Request,
    rt: Runtime,
    *,
    errors_by_section: dict[str, list[str]] | None = None,
    submitted: dict[str, str] | None = None,
    submitted_secrets: set[str] | None = None,
    next_url: str | None = None,
    open_advanced: bool = False,
) -> dict[str, Any]:
    notice = request.query_params.get("notice") or ""
    reason = request.query_params.get("reason") or ""
    section_param = (request.query_params.get("section") or "").strip().lower()
    notice_section = section_param if section_param in SETTING_GROUPS else ""
    notice_data = NOTICE_TEXT.get(notice)
    if notice == "email_fail" and reason:
        notice_data = ("warn", "测试邮件发送失败", reason[:500])
    if notice == "resend_failed" and reason:
        notice_data = ("warn", "周报重发失败", reason[:500])
    errors = errors_by_section or {}
    error_text = "；".join(message for messages in errors.values() for message in messages) or None
    form_values = _display_values(rt.settings, submitted)
    preset_key = _detect_llm_preset(str(form_values.get("llm_base_url") or ""))
    context = _base_context(request, rt, active_nav="settings")
    context.update(
        {
            "has_llm_key": bool(rt.settings.llm_api_key),
            "llm_key_mask": mask_secret(rt.settings.llm_api_key),
            "has_smtp_password": bool(rt.settings.email_smtp_password),
            "smtp_password_mask": mask_secret(rt.settings.email_smtp_password),
            "mailer_configured": rt.mailer.is_configured() if rt.mailer else False,
            "day_choices": DAY_CHOICES,
            "notice_data": notice_data,
            "notice_code": notice,
            "notice_section": notice_section,
            # Kept for backwards compatibility; the template renders errors inside their card.
            "error": error_text,
            "errors_by_section": errors,
            "form_values": form_values,
            "llm_presets": LLM_PROVIDER_PRESETS,
            "llm_preset_key": preset_key,
            "llm_thinking_supported": preset_key == "deepseek",
            "submitted_secrets": submitted_secrets or set(),
            "open_advanced": open_advanced,
            "next_url": next_url or _safe_next(request.query_params.get("next_url") or "/settings"),
        }
    )
    return context


@router.get("/settings", response_class=HTMLResponse, name="settings")
def settings_page(request: Request) -> HTMLResponse:
    rt = _rt(request)
    return templates.TemplateResponse(request, "settings.html", _settings_context(request, rt))


@router.post("/settings")
async def settings_save(request: Request) -> Any:
    rt = _rt(request)
    form = await request.form()
    next_url = _safe_next(str(form.get("next_url") or "/settings"), "/settings")
    present: dict[str, str] = {}
    for field in sorted(EDITABLE_SETTINGS):
        if field not in form:
            continue
        values = form.getlist(field)
        raw = values[-1] if values else ""
        present[field] = str(raw).strip()

    section = _resolve_section(form, list(present))
    if section == "all":
        # Old single-form POST without a section: keep the historical all-fields behaviour.
        allowed_fields = set(FIELD_GROUP)
    elif section in SETTING_GROUPS:
        # New split forms: only the selected card's fields are ever applied.
        allowed_fields = set(SETTING_GROUPS[section])
    else:
        allowed_fields = set()

    updates: dict[str, str] = {}
    for field in sorted(EDITABLE_SETTINGS):
        if field not in present or field not in allowed_fields:
            continue
        raw_str = present[field]
        if field in SECRET_FIELDS and not raw_str:
            continue  # blank secret input means "keep existing"
        updates[field] = raw_str

    errors_by_section: dict[str, list[str]] = {}
    error_fields: list[str] = []
    for field, message in _validate_updates(updates):
        group = FIELD_GROUP.get(field, section if section in SETTING_GROUPS else "llm")
        bucket = errors_by_section.setdefault(group, [])
        if message not in bucket:
            bucket.append(message)
        error_fields.append(field)

    if not errors_by_section:
        try:
            save_settings(rt.settings, updates)
        except Exception as exc:
            group = section if section in SETTING_GROUPS else "llm"
            errors_by_section[group] = [f"{type(exc).__name__}: {exc}"]

    if errors_by_section:
        submitted_secrets = {field for field in SECRET_FIELDS if present.get(field)}
        return templates.TemplateResponse(
            request,
            "settings.html",
            _settings_context(
                request,
                rt,
                errors_by_section=errors_by_section,
                submitted=present,
                submitted_secrets=submitted_secrets,
                next_url=next_url,
                open_advanced=any(field in ADVANCED_LLM_FIELDS for field in error_fields),
            ),
            status_code=422,
        )
    if rt.scheduler is not None:
        try:
            rt.scheduler.refresh()
        except Exception:
            pass

    # Saving settings must never trigger AI evaluation implicitly; only explicit
    # evaluation actions may enqueue work. The email "save & test" button is the
    # only optional follow-up action here, and it only sends a test email.
    after_save = str(form.get("after_save") or "save").strip().lower()
    if section == "email" and after_save == "test":
        if rt.digest is None:
            return RedirectResponse(url=_email_redirect("email_fail", "邮件服务暂不可用，请稍后重试"), status_code=303)
        try:
            result = rt.digest.send_test_email()
        except Exception as exc:
            return RedirectResponse(
                url=_email_redirect("email_fail", f"{type(exc).__name__}: {exc}"),
                status_code=303,
            )
        if result.ok:
            return RedirectResponse(url=_email_redirect("email_ok"), status_code=303)
        return RedirectResponse(url=_email_redirect("email_fail", result.error or "unknown"), status_code=303)

    target_section = section if section in SETTING_GROUPS else None
    return RedirectResponse(url=_saved_redirect(next_url, target_section), status_code=303)


@router.post("/actions/email/test")
def action_email_test(request: Request) -> RedirectResponse:
    rt = _rt(request)
    if rt.digest is None:
        raise HTTPException(status_code=503, detail="Digest service unavailable")
    result = rt.digest.send_test_email()
    if result.ok:
        return RedirectResponse(url=_email_redirect("email_ok"), status_code=303)
    return RedirectResponse(url=_email_redirect("email_fail", result.error or "unknown"), status_code=303)


@router.post("/actions/digest/run")
def action_digest_run(request: Request) -> RedirectResponse:
    rt = _rt(request)
    job, created = enqueue_weekly_digest(rt.settings, rt.queue, force=True)
    return RedirectResponse(url=f"/digests?queued={job.id}#jobs", status_code=303)


@router.get("/digests", response_class=HTMLResponse, name="digests")
def digests_page(request: Request) -> HTMLResponse:
    rt = _rt(request)
    if rt.digest is None:
        raise HTTPException(status_code=503, detail="Digest service unavailable")
    today = local_today(rt.settings.timezone)
    with rt.session() as session:
        digests = rt.digest.latest_digests(session, limit=15)
        views = []
        for d in digests:
            views.append(
                {
                    "id": d.id,
                    "week_start": d.week_start,
                    "week_end": d.week_end,
                    "status": d.status,
                    "status_label": {
                        "sent": "已发送", "generated": "已生成 · 未发送",
                        "failed": "发送失败", "skipped_empty": "无达标论文 · 未发送",
                    }.get(d.status, d.status),
                    "snapshot": d.snapshot_json or {},
                    "papers": (d.snapshot_json or {}).get("total_papers", 0),
                    "topics": (d.snapshot_json or {}).get("topics", []),
                    "generated_at": _fmt_local(d.generated_at, rt.settings.timezone),
                    "sent_at": _fmt_local(d.sent_at, rt.settings.timezone),
                    "recipient": d.recipient,
                    "last_error": d.last_error,
                }
            )
    week_start, week_end = latest_completed_week(today)
    notice = request.query_params.get("notice")
    context = _base_context(request, rt, active_nav="digests")
    context.update(
        {
            "digests": views,
            "queued": request.query_params.get("queued"),
            "next_week_start": week_start,
            "next_week_end": week_end,
            "mailer_configured": rt.mailer.is_configured() if rt.mailer else False,
            "digest_enabled": rt.settings.digest_enabled,
            "schedule_text": f"{dict(DAY_CHOICES).get(rt.settings.weekly_digest_day, rt.settings.weekly_digest_day)} {rt.settings.weekly_digest_hour:02d}:{rt.settings.weekly_digest_minute:02d}（{rt.settings.timezone}）",
            "notice_data": NOTICE_TEXT.get(notice or ""),
            "reason": request.query_params.get("reason") or "",
        }
    )
    return templates.TemplateResponse(request, "digests.html", context)


@router.post("/digests/{digest_id}/resend")
def digest_resend(request: Request, digest_id: int) -> RedirectResponse:
    rt = _rt(request)
    if rt.digest is None:
        raise HTTPException(status_code=503, detail="Digest service unavailable")
    result = rt.digest.resend(digest_id)
    if result.get("ok"):
        return RedirectResponse(url="/digests?notice=resent", status_code=303)
    return RedirectResponse(
        url="/digests?" + urlencode({"notice": "resend_failed", "reason": result.get("error") or "unknown"}),
        status_code=303,
    )


@router.get("/onboarding", response_class=HTMLResponse, name="onboarding")
def onboarding(request: Request) -> HTMLResponse:
    rt = _rt(request)
    today = local_today(rt.settings.timezone)
    with rt.session() as session:
        stats = get_feed_stats(session, today=today)
        topics = rt.topics.list_topics(session) if rt.topics is not None else []
        active_topics = [t for t in topics if t.is_active]
    steps = [
        {"key": "llm", "title": "配置模型 API Key（可选）", "done": rt.ai.configured if rt.ai else False,
         "href": "/settings#llm", "desc": "用于列表速判与按需建模深读；默认 DeepSeek，也可在设置中切换其他 OpenAI 兼容服务。没有 Key 时规则初筛、检索与统计仍可用。"},
        {"key": "topic", "title": "创建候选主题", "done": bool(active_topics),
         "href": "/topics/new", "desc": "为每个候选方向写描述与关键词；选题期可以同时建多个主题。"},
        {"key": "email", "title": "配置每周邮件摘要（可选）", "done": rt.mailer.is_configured() if rt.mailer else False,
         "href": "/settings#email", "desc": "配置 QQ 邮箱 / 163 / Gmail 等 SMTP 授权码与收件人，每周按主题接收精选。"},
        {"key": "data", "title": "等待数据回溯完成", "done": stats.total_research > 0,
         "href": "/status", "desc": f"当前已收录 {stats.total_research} 篇研究型论文；首次启动会自动回溯最近 {rt.settings.backfill_days} 天。"},
    ]
    context = _base_context(request, rt, active_nav="onboarding")
    context.update({"steps": steps, "stats": stats, "has_llm_key": bool(rt.settings.llm_api_key)})
    return templates.TemplateResponse(request, "onboarding.html", context)
