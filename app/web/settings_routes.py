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
DAY_CHOICES = [("mon", "周一"), ("tue", "周二"), ("wed", "周三"), ("thu", "周四"), ("fri", "周五"), ("sat", "周六"), ("sun", "周日")]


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


def _validate_updates(updates: dict[str, str]) -> list[str]:
    errors: list[str] = []
    if "email_smtp_host" in updates:
        host = str(updates["email_smtp_host"]).strip().lower()
        if host and (
            "@" in host
            or "://" in host
            or any(ch.isspace() for ch in host)
            or host in {"qq.com", "163.com", "126.com", "gmail.com", "outlook.com", "hotmail.com", "sina.com"}
        ):
            errors.append(
                "SMTP 主机要填邮件服务器地址（QQ 邮箱为 smtp.qq.com），不是邮箱账号本身；"
                "邮箱账号填在“SMTP 用户名”"
            )
    if "llm_model" in updates and not str(updates["llm_model"]).strip():
        errors.append("模型名称不能为空（默认可用 deepseek-flash）")
    if "llm_base_url" in updates and not str(updates["llm_base_url"]).startswith(("http://", "https://")):
        errors.append("LLM Base URL 需要以 http:// 或 https:// 开头")
    try:
        if "llm_monthly_budget_cny" in updates and float(updates["llm_monthly_budget_cny"]) < 0:
            errors.append("月度预算不能为负")
        for field in ("llm_input_price_per_million_cny", "llm_output_price_per_million_cny"):
            if field in updates and float(updates[field]) < 0:
                errors.append("模型单价不能为负")
        if "email_smtp_port" in updates:
            port = int(updates["email_smtp_port"])
            if not 1 <= port <= 65535:
                errors.append("SMTP 端口需在 1–65535 之间")
        if "daily_ingest_hour" in updates and not 0 <= int(updates["daily_ingest_hour"]) <= 23:
            errors.append("每日抓取小时需在 0–23 之间")
        if "daily_ingest_minute" in updates and not 0 <= int(updates["daily_ingest_minute"]) <= 59:
            errors.append("每日抓取分钟需在 0–59 之间")
        if "weekly_digest_hour" in updates and not 0 <= int(updates["weekly_digest_hour"]) <= 23:
            errors.append("周报小时需在 0–23 之间")
        if "weekly_digest_minute" in updates and not 0 <= int(updates["weekly_digest_minute"]) <= 59:
            errors.append("周报分钟需在 0–59 之间")
    except ValueError:
        errors.append("数字字段格式不正确")
    if "weekly_digest_day" in updates and updates["weekly_digest_day"] not in {d[0] for d in DAY_CHOICES}:
        errors.append("周报星期取值不正确")
    if "email_smtp_security" in updates and updates["email_smtp_security"] not in {"ssl", "starttls", "none"}:
        errors.append("SMTP 安全方式取值不正确")
    return errors


NOTICE_TEXT = {
    "saved": ("ok", "设置已保存", "修改已写入本地 .env 并立即应用到当前进程；定时任务时间已尝试热更新。"),
    "email_ok": ("ok", "测试邮件已发送", "请检查收件箱（也留意垃圾邮件）。"),
    "email_fail": ("warn", "测试邮件发送失败", "请检查 SMTP 主机、端口、安全方式、账号授权码与收件人。"),
    "digest_queued": ("ok", "周报任务已入队", "后台会生成并尝试发送；可在下方“周报”查看结果。"),
    "resent": ("ok", "周报重发已完成", "请查看发送时间与状态。"),
    "resend_failed": ("warn", "周报重发失败", "请检查 SMTP 配置或下方错误信息。"),
}


def _settings_context(request: Request, rt: Runtime, *, error: str | None = None) -> dict[str, Any]:
    notice = request.query_params.get("notice") or ""
    reason = request.query_params.get("reason") or ""
    notice_data = NOTICE_TEXT.get(notice)
    if notice == "email_fail" and reason:
        notice_data = ("warn", "测试邮件发送失败", reason[:500])
    if notice == "resend_failed" and reason:
        notice_data = ("warn", "周报重发失败", reason[:500])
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
            "error": error,
            "next_url": _safe_next(request.query_params.get("next_url") or "/settings"),
            "data_dir": str(rt.settings.data_dir),
            "env_path": str(rt.settings.env_file_path),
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
    updates: dict[str, str] = {}
    for field in sorted(EDITABLE_SETTINGS):
        if field not in form:
            continue
        values = form.getlist(field)
        raw = values[-1] if values else ""
        raw_str = str(raw).strip() if field not in SECRET_FIELDS else str(raw).strip()
        if field in SECRET_FIELDS and not raw_str:
            continue  # blank secret input means "keep existing"
        updates[field] = raw_str
    errors = _validate_updates(updates)
    if errors:
        return templates.TemplateResponse(
            request, "settings.html",
            _settings_context(request, rt, error="；".join(errors)),
            status_code=422,
        )
    try:
        save_settings(rt.settings, updates)
    except Exception as exc:
        return templates.TemplateResponse(
            request, "settings.html",
            _settings_context(request, rt, error=f"{type(exc).__name__}: {exc}"),
            status_code=422,
        )
    if rt.scheduler is not None:
        try:
            rt.scheduler.refresh()
        except Exception:
            pass
    if rt.ai is not None and rt.ai.configured:
        try:
            rt.ai.enqueue_pending_quick_reviews(respect_auto=False)
        except Exception:
            pass
    return RedirectResponse(url=_with_notice(next_url, "saved"), status_code=303)


@router.post("/actions/email/test")
def action_email_test(request: Request) -> RedirectResponse:
    rt = _rt(request)
    if rt.digest is None:
        raise HTTPException(status_code=503, detail="Digest service unavailable")
    result = rt.digest.send_test_email()
    if result.ok:
        return RedirectResponse(url="/settings?notice=email_ok#email", status_code=303)
    return RedirectResponse(
        url="/settings?" + urlencode({"notice": "email_fail", "reason": result.error or "unknown"}) + "#email",
        status_code=303,
    )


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
        {"key": "llm", "title": "配置 DeepSeek API Key", "done": rt.ai.configured if rt.ai else False,
         "href": "/settings#llm", "desc": "用于列表速判与按需建模深读；没有 Key 时规则初筛、检索与统计仍可用。"},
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
