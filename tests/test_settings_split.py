from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import func, select

from app.catalog.repository import get_journal_by_code
from app.core.env_store import EDITABLE_SETTINGS
from app.core.timeutil import local_today, utcnow
from app.digest.mailer import SendResult, SMTPMailer
from app.jobs.models import Job
from app.papers.models import Paper, PaperAuthor
from app.topics.models import TopicPaperMatch
from app.web.settings_routes import FIELD_GROUP, NOTICE_TEXT, SETTING_GROUPS


class FakeMailer:
    """Records send attempts and never touches a real SMTP server."""

    def __init__(self, ok: bool = True, error: str | None = None, configured: bool = True):
        self.ok = ok
        self.error = error
        self.configured = configured
        self.calls: list[dict] = []

    def is_configured(self) -> bool:
        return self.configured

    def send(self, **kwargs) -> SendResult:
        self.calls.append(kwargs)
        if not self.configured:
            return SendResult(ok=False, error="SMTP 未配置（需要 host、from、to）")
        if self.ok:
            return SendResult(ok=True, recipient="reader@example.org")
        return SendResult(ok=False, recipient="reader@example.org", error=self.error or "simulated smtp failure")


class FakeScheduler:
    def __init__(self) -> None:
        self.refresh_count = 0

    def refresh(self) -> None:
        self.refresh_count += 1


FORM_TAG_RE = re.compile(r"<form\b[^>]*>", re.I)
BUTTON_RE = re.compile(r"<button\b[^>]*>.*?</button>", re.I | re.S)


def _attr(tag: str, name: str) -> str | None:
    match = re.search(rf'\b{name}="([^"]*)"', tag)
    return match.group(1) if match else None


def _form_region(html: str, section: str) -> str:
    match = re.search(rf'<form\b[^>]*\bid="{section}"[^>]*>', html)
    assert match is not None, f"missing form #{section}"
    end = html.find("</form>", match.end())
    assert end != -1, f"unclosed form #{section}"
    return html[match.start() : end + len("</form>")]


def _button_with_text(html: str, text: str) -> str:
    for tag in BUTTON_RE.findall(html):
        if text in tag:
            return tag
    raise AssertionError(f"button not found: {text}")


def _add_matched_paper(runtime) -> tuple[int, int]:
    """Insert one research paper and an active topic whose keyword rules match it."""
    settings = runtime.settings
    now = utcnow()
    with runtime.session() as session:
        journal = get_journal_by_code(session, "mnsc")
        assert journal is not None
        paper = Paper(
            dedupe_key="doi:10.1287/mnsc.2099.9101",
            doi="10.1287/mnsc.2099.9101",
            journal_id=journal.id,
            title="Platform Design with Strategic Sellers",
            abstract="We study platform design and marketplace pricing with strategic sellers.",
            abstract_source="crossref",
            has_abstract=True,
            item_type_raw="journal-article",
            is_research=True,
            online_date=local_today(settings.timezone) - timedelta(days=1),
            online_date_source="crossref:published-online",
            online_date_precision="day",
            url="https://doi.org/10.1287/mnsc.2099.9101",
            first_seen_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(paper)
        session.flush()
        session.add(PaperAuthor(paper_id=paper.id, position=0, display_name="Alice Zhang"))
        session.commit()
        paper_id = paper.id
    topic = runtime.topics.create_topic(
        name="平台运营",
        description="关注平台与双边市场的定价、准入与竞争。",
        include_keywords="platform\nmarketplace",
        exclude_keywords="call for papers",
        push_threshold=80,
    )
    with runtime.session() as session:
        matched = session.scalar(
            select(func.count(TopicPaperMatch.paper_id)).where(TopicPaperMatch.topic_id == topic.id)
        )
        assert matched == 1
    return paper_id, topic.id


def _quick_review_jobs(runtime) -> list[Job]:
    with runtime.session() as session:
        return list(session.scalars(select(Job).where(Job.type == "quick_review")).all())


def _email_form_data(**overrides: str) -> dict[str, str]:
    data = {
        "section": "email",
        "next_url": "/settings",
        "email_smtp_host": "smtp.qq.com",
        "email_smtp_port": "465",
        "email_smtp_security": "ssl",
        "email_smtp_username": "sender@qq.com",
        "email_smtp_password": "fresh-auth-code-6666",
        "email_from": "sender@qq.com",
        "email_to": "reader@example.org",
        "digest_enabled": "true",
        "weekly_digest_day": "tue",
        "weekly_digest_hour": "9",
        "weekly_digest_minute": "5",
    }
    data.update(overrides)
    return data


# --------------------------------------------------------------------------- page


def test_setting_groups_cover_every_editable_field():
    assert set(SETTING_GROUPS) == {"llm", "email", "schedule"}
    assert set(FIELD_GROUP) == set(EDITABLE_SETTINGS)
    flattened = [field for fields in SETTING_GROUPS.values() for field in fields]
    assert len(flattened) == len(set(flattened)) == len(EDITABLE_SETTINGS)


def test_settings_page_renders_three_independent_forms_and_their_controls(runtime, client):
    resp = client.get("/settings")
    assert resp.status_code == 200
    html = resp.text

    opens = FORM_TAG_RE.findall(html)
    assert len(opens) == 3
    assert html.count("</form>") == 3
    ids = []
    for tag in opens:
        assert _attr(tag, "method") == "post"
        assert _attr(tag, "action") == "/settings"
        assert "settings-card" in (_attr(tag, "class") or "").split()
        ids.append(_attr(tag, "id"))
    assert ids == ["llm", "email", "schedule"]
    # no whole-page save form and no sticky savebar remain
    assert "保存全部设置" not in html
    assert "settings-savebar" not in html
    # the about/help card is plain information, outside every form
    assert 'id="about"' in html and "关于与帮助" in html
    assert html.index('id="about"') > html.index("</form>")
    # the new stylesheet is linked and served
    assert '<link rel="stylesheet" href="/static/settings.css">' in html
    css = client.get("/static/settings.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    for selector in (".settings-card-actions", ".settings-inline-notice", ".settings-inline-error", "@media"):
        assert selector in css.text

    for section, fields in SETTING_GROUPS.items():
        region = _form_region(html, section)
        assert f'<input type="hidden" name="section" value="{section}">' in region
        assert 'name="next_url"' in region
        for field in fields:
            assert f'name="{field}"' in region, f"{field} missing from #{section}"
        for field in set(EDITABLE_SETTINGS) - set(fields):
            assert f'name="{field}"' not in region, f"{field} leaked into #{section}"

    llm_form = _form_region(html, "llm")
    assert "保存 AI 设置" in llm_form
    assert '<details class="advanced-settings">' in llm_form  # collapsed by default
    for advanced_id in ("llm_model", "llm_base_url", "llm_input_price_per_million_cny", "llm_output_price_per_million_cny", "llm_thinking_enabled"):
        assert f'id="{advanced_id}"' in llm_form
    assert 'id="llm_api_key"' in llm_form and 'type="password"' in _form_region(html, "llm")
    assert 'name="ai_auto_enabled"' in llm_form
    assert "启用自动 AI 速判" in llm_form

    email_form = _form_region(html, "email")
    main = _button_with_text(email_form, "保存邮箱设置并发送测试邮件")
    assert _attr(main, "type") == "submit"
    assert _attr(main, "name") == "after_save" and _attr(main, "value") == "test"
    save_only = _button_with_text(email_form, "仅保存邮件设置")
    assert _attr(save_only, "name") == "after_save" and _attr(save_only, "value") == "save"
    test_saved = _button_with_text(email_form, "测试已保存配置")
    assert _attr(test_saved, "formaction") == "/actions/email/test"
    assert _attr(test_saved, "formmethod") == "post"
    assert "测试邮件通道" not in html  # the old outside-form test card is gone

    schedule_form = _form_region(html, "schedule")
    assert "保存抓取时间" in schedule_form
    assert "每日增量回看窗口" in schedule_form
    assert f"{runtime.settings.incremental_lookback_days} 天" in schedule_form


# --------------------------------------------------------------------- saving groups


def test_each_group_saves_independently_and_only_touches_its_own_fields(runtime, client):
    settings = runtime.settings
    scheduler = FakeScheduler()
    runtime.scheduler = scheduler
    settings.llm_api_key = "sk-initial-0000"
    settings.llm_model = "deepseek-flash"
    settings.llm_base_url = "https://api.deepseek.com"
    settings.llm_monthly_budget_cny = 20.0
    settings.llm_input_price_per_million_cny = 2.16
    settings.llm_output_price_per_million_cny = 8.64
    settings.llm_thinking_enabled = False
    settings.ai_auto_enabled = True
    settings.email_smtp_host = "smtp.old.example"
    settings.email_smtp_port = 465
    settings.email_smtp_security = "ssl"
    settings.email_smtp_username = "old@example.org"
    settings.email_smtp_password = "old-auth-code"
    settings.email_from = "old@example.org"
    settings.email_to = "old-recipient@example.org"
    settings.digest_enabled = True
    settings.weekly_digest_day = "mon"
    settings.weekly_digest_hour = 8
    settings.weekly_digest_minute = 0
    settings.daily_ingest_hour = 7
    settings.daily_ingest_minute = 0
    env_path = settings.env_file_path
    assert not env_path.exists()

    # ---- AI group
    llm_payload = {
        "section": "llm",
        "next_url": "/settings",
        "llm_api_key": "sk-new-secret-5678",
        "llm_monthly_budget_cny": "42.5",
        "ai_auto_enabled": "0",
        "llm_model": "deepseek-reasoner",
        "llm_base_url": "https://llm.example.org/v1",
        "llm_input_price_per_million_cny": "1.25",
        "llm_output_price_per_million_cny": "7.5",
        "llm_thinking_enabled": "true",
    }
    resp = client.post("/settings", data=llm_payload, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=llm#llm"
    assert scheduler.refresh_count == 1
    assert settings.llm_api_key == "sk-new-secret-5678"
    assert settings.llm_model == "deepseek-reasoner"
    assert settings.llm_base_url == "https://llm.example.org/v1"
    assert settings.llm_monthly_budget_cny == 42.5
    assert settings.llm_input_price_per_million_cny == 1.25
    assert settings.llm_output_price_per_million_cny == 7.5
    assert settings.llm_thinking_enabled is True
    assert settings.ai_auto_enabled is False
    # email and schedule are untouched
    assert settings.email_smtp_host == "smtp.old.example"
    assert settings.email_smtp_username == "old@example.org"
    assert settings.email_smtp_password == "old-auth-code"
    assert settings.email_to == "old-recipient@example.org"
    assert settings.weekly_digest_day == "mon" and settings.weekly_digest_hour == 8
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (7, 0)
    env_text = env_path.read_text(encoding="utf-8")
    assert "UTD_LLM_API_KEY=sk-new-secret-5678" in env_text
    assert "UTD_LLM_MODEL=deepseek-reasoner" in env_text
    assert "UTD_AI_AUTO_ENABLED=False" in env_text
    assert "UTD_EMAIL_SMTP_HOST" not in env_text and "UTD_DAILY_INGEST_HOUR" not in env_text

    # blank secret keeps the stored key; fields omitted from the form are not rewritten
    resp = client.post(
        "/settings",
        data={"section": "llm", "llm_api_key": "", "llm_monthly_budget_cny": "43"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=llm#llm"
    assert scheduler.refresh_count == 2
    assert settings.llm_api_key == "sk-new-secret-5678"
    assert settings.llm_model == "deepseek-reasoner"
    assert settings.llm_monthly_budget_cny == 43.0
    assert "UTD_LLM_MONTHLY_BUDGET_CNY=43.0" in env_path.read_text(encoding="utf-8")

    # fields from another group are ignored when the explicit section is llm
    resp = client.post(
        "/settings",
        data={
            "section": "llm",
            "next_url": "/settings",
            "llm_model": "deepseek-reasoner",
            "email_smtp_host": "smtp.injected.example",
            "email_to": "injected@example.org",
            "daily_ingest_hour": "23",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert scheduler.refresh_count == 3
    assert settings.email_smtp_host == "smtp.old.example"
    assert settings.email_to == "old-recipient@example.org"
    assert settings.daily_ingest_hour == 7
    env_text = env_path.read_text(encoding="utf-8")
    assert "smtp.injected.example" not in env_text and "UTD_DAILY_INGEST_HOUR" not in env_text

    # ---- Email group
    email_payload = _email_form_data(
        email_smtp_host="smtp.new.example",
        email_smtp_port="587",
        email_smtp_security="starttls",
        email_smtp_username="mailer@example.org",
        email_smtp_password="new-auth-code-9999",
        email_from="mailer@example.org",
        email_to="reader@example.org, second@example.org",
        weekly_digest_day="fri",
        weekly_digest_hour="9",
        weekly_digest_minute="30",
    )
    resp = client.post("/settings", data=email_payload, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=email#email"
    assert scheduler.refresh_count == 4
    assert settings.email_smtp_host == "smtp.new.example"
    assert settings.email_smtp_port == 587
    assert settings.email_smtp_security == "starttls"
    assert settings.email_smtp_username == "mailer@example.org"
    assert settings.email_smtp_password == "new-auth-code-9999"
    assert settings.email_from == "mailer@example.org"
    assert settings.email_to == "reader@example.org, second@example.org"
    assert settings.weekly_digest_day == "fri"
    assert settings.weekly_digest_hour == 9 and settings.weekly_digest_minute == 30
    # AI and schedule remain as the llm save left them
    assert settings.llm_api_key == "sk-new-secret-5678"
    assert settings.llm_model == "deepseek-reasoner"
    assert settings.llm_monthly_budget_cny == 43.0
    assert settings.ai_auto_enabled is False
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (7, 0)
    env_text = env_path.read_text(encoding="utf-8")
    assert "UTD_EMAIL_SMTP_HOST=smtp.new.example" in env_text
    assert "UTD_EMAIL_SMTP_PASSWORD=new-auth-code-9999" in env_text
    assert "UTD_WEEKLY_DIGEST_DAY=fri" in env_text
    assert "UTD_LLM_MONTHLY_BUDGET_CNY=43.0" in env_text

    # ---- Schedule group
    resp = client.post(
        "/settings",
        data={"section": "schedule", "next_url": "/settings", "daily_ingest_hour": "5", "daily_ingest_minute": "45"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=schedule#schedule"
    assert scheduler.refresh_count == 5
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (5, 45)
    # AI and email stay as their own saves left them
    assert settings.llm_model == "deepseek-reasoner" and settings.llm_monthly_budget_cny == 43.0
    assert settings.email_smtp_host == "smtp.new.example"
    assert settings.email_to == "reader@example.org, second@example.org"
    assert settings.weekly_digest_hour == 9 and settings.weekly_digest_minute == 30
    env_text = env_path.read_text(encoding="utf-8")
    assert "UTD_DAILY_INGEST_HOUR=5" in env_text and "UTD_DAILY_INGEST_MINUTE=45" in env_text
    assert "UTD_EMAIL_SMTP_HOST=smtp.new.example" in env_text

    # next_url other than /settings keeps its old behaviour and gets no section anchor
    resp = client.post(
        "/settings",
        data={"section": "schedule", "next_url": "/onboarding", "daily_ingest_hour": "6", "daily_ingest_minute": "5"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/onboarding?notice=saved"
    assert scheduler.refresh_count == 6
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (6, 5)

    page = client.get("/settings")
    assert page.status_code == 200
    html = page.text
    assert 'value="deepseek-reasoner"' in _form_region(html, "llm")
    assert 'value="smtp.new.example"' in _form_region(html, "email")
    assert 'value="6"' in _form_region(html, "schedule") and 'value="5"' in _form_region(html, "schedule")
    assert "new-auth-code-9999" not in html and "sk-new-secret-5678" not in html


# ------------------------------------------------------------- validation errors


def test_llm_validation_error_only_in_llm_card_and_preserves_input(runtime, client):
    settings = runtime.settings
    scheduler = FakeScheduler()
    runtime.scheduler = scheduler
    settings.llm_api_key = "sk-existing-1111"
    settings.llm_model = "deepseek-flash"
    settings.llm_base_url = "https://api.deepseek.com"
    settings.llm_monthly_budget_cny = 20.0
    settings.ai_auto_enabled = True
    settings.email_smtp_host = "smtp.existing.example"
    settings.email_to = "existing@example.org"
    settings.daily_ingest_hour = 7

    resp = client.post(
        "/settings",
        data={
            "section": "llm",
            "next_url": "/onboarding",
            "llm_api_key": "sk-typed-but-not-saved-2222",
            "llm_monthly_budget_cny": "12.5",
            "ai_auto_enabled": "0",
            "llm_model": "my-custom-model",
            "llm_base_url": "ftp://bad.example/v1",
            "llm_input_price_per_million_cny": "1.5",
            "llm_output_price_per_million_cny": "6.5",
            "llm_thinking_enabled": "true",
        },
    )
    assert resp.status_code == 422
    html = resp.text
    llm_form = _form_region(html, "llm")
    email_form = _form_region(html, "email")
    schedule_form = _form_region(html, "schedule")
    error_text = "模型 API 地址（Base URL）需要以 http:// 或 https:// 开头"
    assert error_text in llm_form
    assert error_text not in email_form and error_text not in schedule_form
    assert html.count(error_text) == 1  # no global duplicate outside the card
    assert "AI 设置未保存" in llm_form
    assert "AI 设置未保存" not in email_form and "AI 设置未保存" not in schedule_form
    assert "设置未保存" not in html[: html.index("<form")]

    # just-typed non-secret fields come back; the advanced section opens to expose the bad URL
    assert 'value="ftp://bad.example/v1"' in llm_form
    assert 'value="my-custom-model"' in llm_form
    assert 'value="12.5"' in llm_form
    assert 'value="1.5"' in llm_form
    # Base URL is now a primary field, so this error does not need to open advanced pricing options.
    assert '<details class="advanced-settings">' in llm_form
    assert 'name="next_url" value="/onboarding"' in llm_form
    # the typed and stored secrets are never echoed
    assert "sk-typed-but-not-saved-2222" not in html
    assert "sk-existing-1111" not in html
    assert "已填写新值，但本次未保存" in llm_form

    # nothing was saved by this failed submit
    assert settings.llm_api_key == "sk-existing-1111"
    assert settings.llm_model == "deepseek-flash"
    assert settings.llm_base_url == "https://api.deepseek.com"
    assert settings.llm_monthly_budget_cny == 20.0
    assert settings.llm_thinking_enabled is False
    assert settings.ai_auto_enabled is True
    assert not settings.env_file_path.exists()
    assert scheduler.refresh_count == 0
    # other groups were not touched either
    assert settings.email_smtp_host == "smtp.existing.example"
    assert settings.daily_ingest_hour == 7


def test_email_validation_error_only_in_email_card_preserves_input_and_does_not_save(runtime, client):
    settings = runtime.settings
    scheduler = FakeScheduler()
    runtime.scheduler = scheduler
    fake = FakeMailer()
    runtime.digest.mailer = fake
    runtime.mailer = fake
    settings.llm_api_key = "sk-keep-3333"
    settings.llm_model = "deepseek-flash"
    settings.llm_monthly_budget_cny = 20.0
    settings.email_smtp_host = "smtp.keep.example"
    settings.email_smtp_port = 465
    settings.email_smtp_security = "ssl"
    settings.email_smtp_username = "keep@example.org"
    settings.email_smtp_password = "keep-auth-code"
    settings.email_from = "keep@example.org"
    settings.email_to = "keep-recipient@example.org"
    settings.digest_enabled = True
    settings.weekly_digest_day = "mon"
    settings.weekly_digest_hour = 8
    settings.weekly_digest_minute = 0
    settings.daily_ingest_hour = 7

    resp = client.post(
        "/settings",
        data={
            "section": "email",
            "next_url": "/settings",
            "after_save": "test",
            "email_smtp_host": "someone@example.com",
            "email_smtp_port": "587",
            "email_smtp_security": "starttls",
            "email_smtp_username": "someone@example.com",
            "email_smtp_password": "typed-new-auth-code-4444",
            "email_from": "new-sender@example.org",
            "email_to": "new-recipient@example.org",
            "digest_enabled": "false",
            "weekly_digest_day": "wed",
            "weekly_digest_hour": "10",
            "weekly_digest_minute": "15",
        },
    )
    assert resp.status_code == 422
    html = resp.text
    llm_form = _form_region(html, "llm")
    email_form = _form_region(html, "email")
    schedule_form = _form_region(html, "schedule")
    error_text = "SMTP 主机要填邮件服务器地址"
    assert error_text in email_form
    assert error_text not in llm_form and error_text not in schedule_form
    assert html.count(error_text) == 1
    assert "邮件设置未保存" in email_form
    assert "设置未保存" not in html[: html.index("<form")]

    # just-typed non-secret values are preserved inside the email card
    assert 'value="someone@example.com"' in email_form
    assert 'value="587"' in email_form
    assert 'value="new-recipient@example.org"' in email_form
    assert 'value="new-sender@example.org"' in email_form
    assert 'value="10"' in email_form and 'value="15"' in email_form
    assert '<option value="wed" selected>' in email_form
    assert "typed-new-auth-code-4444" not in html
    assert "keep-auth-code" not in html

    # the email group is completely unsaved (no partial write)
    assert settings.email_smtp_host == "smtp.keep.example"
    assert settings.email_smtp_port == 465
    assert settings.email_smtp_security == "ssl"
    assert settings.email_smtp_username == "keep@example.org"
    assert settings.email_smtp_password == "keep-auth-code"
    assert settings.email_from == "keep@example.org"
    assert settings.email_to == "keep-recipient@example.org"
    assert settings.digest_enabled is True
    assert settings.weekly_digest_day == "mon"
    assert settings.weekly_digest_hour == 8 and settings.weekly_digest_minute == 0
    # validation failed before the "save and test" follow-up: no email, no refresh, no env write
    assert fake.calls == []
    assert scheduler.refresh_count == 0
    assert not settings.env_file_path.exists()
    # other groups untouched
    assert settings.llm_monthly_budget_cny == 20.0 and settings.daily_ingest_hour == 7


def test_schedule_validation_error_is_local_and_keeps_typed_values(runtime, client):
    settings = runtime.settings
    scheduler = FakeScheduler()
    runtime.scheduler = scheduler
    settings.daily_ingest_hour = 7
    settings.daily_ingest_minute = 0

    resp = client.post(
        "/settings",
        data={"section": "schedule", "next_url": "/settings", "daily_ingest_hour": "25", "daily_ingest_minute": "10"},
    )
    assert resp.status_code == 422
    html = resp.text
    llm_form = _form_region(html, "llm")
    email_form = _form_region(html, "email")
    schedule_form = _form_region(html, "schedule")
    error_text = "每日抓取小时需在 0–23 之间"
    assert error_text in schedule_form
    assert error_text not in llm_form and error_text not in email_form
    assert html.count(error_text) == 1
    assert "抓取设置未保存" in schedule_form
    assert "设置未保存" not in html[: html.index("<form")]
    assert 'value="25"' in schedule_form and 'value="10"' in schedule_form
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (7, 0)
    assert scheduler.refresh_count == 0


# ----------------------------------------------------------------- email actions


def test_save_email_and_send_test_email_success(runtime, client):
    settings = runtime.settings
    fake = FakeMailer(ok=True)
    runtime.digest.mailer = fake
    runtime.mailer = fake
    settings.llm_api_key = "sk-keep-5555"
    settings.llm_model = "deepseek-flash"
    settings.llm_monthly_budget_cny = 20.0
    settings.daily_ingest_hour = 7
    settings.daily_ingest_minute = 0

    resp = client.post("/settings", data=_email_form_data(after_save="test"), follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=email_ok&section=email#email"

    # settings were saved before the test email went out
    assert settings.email_smtp_host == "smtp.qq.com"
    assert settings.email_smtp_port == 465
    assert settings.email_smtp_security == "ssl"
    assert settings.email_smtp_password == "fresh-auth-code-6666"
    assert settings.email_from == "sender@qq.com"
    assert settings.email_to == "reader@example.org"
    assert settings.weekly_digest_day == "tue" and settings.weekly_digest_hour == 9 and settings.weekly_digest_minute == 5
    assert "UTD_EMAIL_SMTP_HOST=smtp.qq.com" in settings.env_file_path.read_text(encoding="utf-8")
    # other groups stay untouched
    assert settings.llm_monthly_budget_cny == 20.0 and settings.daily_ingest_hour == 7

    # exactly one test email, sent through the digest service's test helper
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert "测试" in call["subject"]
    assert "测试邮件" in call["text_body"]
    assert "测试邮件" in call["html_body"]
    assert "to" not in call  # uses the freshly saved recipient list

    # the redirect page shows success globally and inside the email card only
    page = client.get(resp.headers["location"].split("#")[0])
    assert page.status_code == 200
    html = page.text
    assert html.count("测试邮件已发送") >= 2
    email_form = _form_region(html, "email")
    assert "测试邮件已发送" in email_form
    assert "测试邮件已发送" not in _form_region(html, "llm")
    assert "测试邮件已发送" not in _form_region(html, "schedule")
    assert "fresh-auth-code-6666" not in html


def test_save_email_and_send_test_email_failure_keeps_saved_settings_and_shows_reason(runtime, client):
    settings = runtime.settings
    reason = "smtplib.SMTPServerDisconnected: connection refused by smtp.failing.example"
    fake = FakeMailer(ok=False, error=reason)
    runtime.digest.mailer = fake
    runtime.mailer = fake

    resp = client.post(
        "/settings",
        data=_email_form_data(
            email_smtp_host="smtp.failing.example",
            email_smtp_port="2525",
            email_smtp_security="none",
            after_save="test",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    location = resp.headers["location"]
    parts = urlsplit(location)
    assert parts.path == "/settings" and parts.fragment == "email"
    query = parse_qs(parts.query)
    assert query["notice"] == ["email_fail"]
    assert query["section"] == ["email"]
    assert reason in query["reason"][0]

    # the save itself succeeded and is not rolled back because the test email failed
    assert settings.email_smtp_host == "smtp.failing.example"
    assert settings.email_to == "reader@example.org"
    assert "UTD_EMAIL_SMTP_HOST=smtp.failing.example" in settings.env_file_path.read_text(encoding="utf-8")
    # exactly one send attempt, and no second attempt / no retry loop
    assert len(fake.calls) == 1

    page = client.get(location.split("#")[0])
    assert page.status_code == 200
    html = page.text
    email_form = _form_region(html, "email")
    assert html.count("测试邮件发送失败") >= 2
    assert "测试邮件发送失败" in email_form
    assert "SMTPServerDisconnected" in email_form
    assert "connection refused by smtp.failing.example" in email_form
    assert "测试邮件发送失败" not in _form_region(html, "llm")
    assert 'value="smtp.failing.example"' in email_form


def test_save_email_and_send_test_without_smtp_config_reports_failure_truthfully(runtime, client):
    settings = runtime.settings
    # Real SMTPMailer: with empty host/from/to it returns "not configured" before any socket is opened.
    real_mailer = SMTPMailer(settings)
    runtime.digest.mailer = real_mailer
    runtime.mailer = real_mailer

    resp = client.post(
        "/settings",
        data=_email_form_data(
            email_smtp_host="",
            email_smtp_username="",
            email_smtp_password="",
            email_from="",
            email_to="",
            after_save="test",
        ),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    parts = urlsplit(resp.headers["location"])
    query = parse_qs(parts.query)
    assert parts.fragment == "email"
    assert query["notice"] == ["email_fail"]
    assert query["section"] == ["email"]
    assert "SMTP 未配置" in query["reason"][0]
    # the empty values were still saved as requested
    assert settings.email_smtp_host == "" and settings.email_to == ""

    page = client.get(resp.headers["location"].split("#")[0])
    assert page.status_code == 200
    email_form = _form_region(page.text, "email")
    assert "测试邮件发送失败" in email_form
    assert "SMTP 未配置" in email_form


def test_email_save_only_does_not_send_test_email(runtime, client):
    settings = runtime.settings
    fake = FakeMailer(ok=True)
    runtime.digest.mailer = fake
    runtime.mailer = fake

    resp = client.post("/settings", data=_email_form_data(after_save="save"), follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=email#email"
    assert settings.email_smtp_host == "smtp.qq.com"
    assert settings.email_to == "reader@example.org"
    assert fake.calls == []  # saving only must not send any email

    page = client.get(resp.headers["location"].split("#")[0])
    assert page.status_code == 200
    email_form = _form_region(page.text, "email")
    assert "邮件设置已保存" in email_form
    assert "未发送测试邮件" in email_form
    assert "测试邮件已发送" not in page.text
    assert "测试邮件发送失败" not in page.text

    # an email POST without after_save also defaults to save-only
    payload = _email_form_data()
    resp2 = client.post("/settings", data=payload, follow_redirects=False)
    assert resp2.status_code == 303
    assert resp2.headers["location"] == "/settings?notice=saved&section=email#email"
    assert fake.calls == []


def test_test_saved_config_action_does_not_save_pending_form_edits(runtime, client):
    settings = runtime.settings
    fake = FakeMailer(ok=True)
    runtime.digest.mailer = fake
    runtime.mailer = fake
    settings.email_smtp_host = "smtp.saved.example"
    settings.email_from = "saved@example.org"
    settings.email_to = "saved-recipient@example.org"

    # A browser submits the whole email form to formaction="/actions/email/test"; the route
    # must only test the already-saved config and ignore the pending edits in the POST body.
    resp = client.post(
        "/actions/email/test",
        data={
            "section": "email",
            "after_save": "test",
            "email_smtp_host": "smtp.unsaved.example",
            "email_from": "unsaved@example.org",
            "email_to": "unsaved@example.org",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=email_ok&section=email#email"
    assert settings.email_smtp_host == "smtp.saved.example"
    assert settings.email_from == "saved@example.org"
    assert settings.email_to == "saved-recipient@example.org"
    assert len(fake.calls) == 1
    env_text = settings.env_file_path.read_text(encoding="utf-8") if settings.env_file_path.exists() else ""
    assert "smtp.unsaved.example" not in env_text

    page = client.get(resp.headers["location"].split("#")[0])
    assert page.status_code == 200
    html = page.text
    email_form = _form_region(html, "email")
    assert html.count("测试邮件已发送") >= 2
    assert 'value="smtp.saved.example"' in email_form
    assert "smtp.unsaved.example" not in html


# --------------------------------------------------- no implicit AI enqueueing


def test_saving_settings_never_enqueues_pending_ai_quick_reviews(runtime, client, monkeypatch):
    settings = runtime.settings
    settings.llm_api_key = "sk-review-7777"
    settings.ai_auto_enabled = False
    settings.llm_model = "deepseek-flash"
    settings.llm_base_url = "https://api.deepseek.com"
    settings.llm_monthly_budget_cny = 20.0
    settings.llm_input_price_per_million_cny = 2.16
    settings.llm_output_price_per_million_cny = 8.64
    settings.llm_thinking_enabled = False
    paper_id, _topic_id = _add_matched_paper(runtime)
    assert _quick_review_jobs(runtime) == []

    calls: list[dict] = []
    original = runtime.ai.enqueue_pending_quick_reviews

    def spy(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime.ai, "enqueue_pending_quick_reviews", spy)

    # 1) Save AI settings while auto evaluation is OFF and a key is configured.
    #    The old settings_save called enqueue_pending_quick_reviews(respect_auto=False) here,
    #    which would have queued a paid quick review for the matching paper.
    resp = client.post(
        "/settings",
        data={
            "section": "llm",
            "next_url": "/settings",
            "llm_api_key": "",
            "llm_monthly_budget_cny": "30",
            "ai_auto_enabled": "0",
            "llm_model": "deepseek-flash",
            "llm_base_url": "https://api.deepseek.com",
            "llm_input_price_per_million_cny": "2.16",
            "llm_output_price_per_million_cny": "8.64",
            "llm_thinking_enabled": "0",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert settings.ai_auto_enabled is False
    assert settings.llm_api_key == "sk-review-7777"
    assert calls == []
    assert _quick_review_jobs(runtime) == []

    # 2) Turning auto evaluation ON through the settings form saves the flag but still
    #    does not enqueue anything by itself.
    resp = client.post(
        "/settings",
        data={
            "section": "llm",
            "next_url": "/settings",
            "llm_monthly_budget_cny": "30",
            "ai_auto_enabled": "true",
            "llm_model": "deepseek-flash",
            "llm_base_url": "https://api.deepseek.com",
            "llm_input_price_per_million_cny": "2.16",
            "llm_output_price_per_million_cny": "8.64",
            "llm_thinking_enabled": "0",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert settings.ai_auto_enabled is True
    assert calls == []
    assert _quick_review_jobs(runtime) == []

    fake = FakeMailer(ok=True)
    runtime.digest.mailer = fake
    runtime.mailer = fake

    # 3) Email save-only: no AI enqueueing and no email sending.
    resp = client.post("/settings", data=_email_form_data(after_save="save"), follow_redirects=False)
    assert resp.status_code == 303
    assert fake.calls == []
    assert calls == []
    assert _quick_review_jobs(runtime) == []

    # 4) Email "save & test": the only follow-up side effect is the explicitly requested test email.
    resp = client.post("/settings", data=_email_form_data(after_save="test"), follow_redirects=False)
    assert resp.status_code == 303
    assert "notice=email_ok" in resp.headers["location"]
    assert len(fake.calls) == 1
    assert calls == []
    assert _quick_review_jobs(runtime) == []

    # 5) Schedule save.
    resp = client.post(
        "/settings",
        data={"section": "schedule", "next_url": "/settings", "daily_ingest_hour": "6", "daily_ingest_minute": "25"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (6, 25)
    assert calls == []
    assert _quick_review_jobs(runtime) == []

    # Positive control: the preseeded paper/topic/key really are eligible, so a direct
    # explicit enqueue call (not a settings save) does create quick_review work.
    result = original(respect_auto=False)
    assert result["enqueued"] == 1
    jobs = _quick_review_jobs(runtime)
    assert len(jobs) == 1
    assert jobs[0].payload_json["paper_id"] == paper_id


# ----------------------------------------------- backwards compatibility & leaks


def test_legacy_posts_without_section_are_inferred_from_fields(runtime, client):
    settings = runtime.settings
    scheduler = FakeScheduler()
    runtime.scheduler = scheduler

    resp = client.post(
        "/settings",
        data={"email_smtp_host": "smtp.inferred.example", "next_url": "/settings"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=email#email"
    assert settings.email_smtp_host == "smtp.inferred.example"

    resp = client.post(
        "/settings",
        data={"daily_ingest_hour": "4", "daily_ingest_minute": "35"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?notice=saved&section=schedule#schedule"
    assert (settings.daily_ingest_hour, settings.daily_ingest_minute) == (4, 35)

    resp = client.post("/settings", data={"llm_model": ""})
    assert resp.status_code == 422
    assert "模型名称不能为空" in _form_region(resp.text, "llm")
    assert "模型名称不能为空" not in _form_region(resp.text, "email")
    assert scheduler.refresh_count == 2


def test_saved_notice_and_page_never_expose_internal_file_details(runtime, client):
    settings = runtime.settings
    for text in NOTICE_TEXT["saved"][1:]:
        for banned in (".env", "数据目录", "环境文件"):
            assert banned not in text

    resp = client.post(
        "/settings",
        data={"section": "llm", "next_url": "/settings", "llm_monthly_budget_cny": "21"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = client.get(resp.headers["location"].split("#")[0])
    assert page.status_code == 200
    html = page.text
    for banned in (".env", "数据目录", "环境文件", str(settings.data_dir), str(settings.env_file_path), "保存全部设置"):
        assert banned not in html, banned
    assert "设置已保存" in html
    assert "AI 设置已保存" in _form_region(html, "llm")
    assert "AI 设置已保存" not in _form_region(html, "email")


# ------------------------------------------------- AI provider choice (not DeepSeek-only)


def test_llm_card_offers_multiple_providers_and_matches_saved_service(runtime, client):
    settings = runtime.settings
    settings.llm_api_key = "sk-provider-0000"
    settings.llm_base_url = "https://api.deepseek.com"
    settings.llm_model = "deepseek-flash"
    settings.llm_thinking_enabled = False
    html = client.get("/settings").text
    llm_form = _form_region(html, "llm")
    # Branding is provider-neutral; DeepSeek is one selectable preset among several.
    assert "大模型服务" in llm_form and "DeepSeek 大模型" not in llm_form
    assert "模型 API Key" in llm_form and "DeepSeek API Key" not in html
    assert re.search(r'<option value="deepseek"[^>]*\bselected\b', llm_form)
    for label in ("DeepSeek 官方", "OpenAI 官方", "通义千问（阿里云百炼）", "月之暗面 Kimi", "硅基流动 SiliconFlow", "OpenRouter", "本地 Ollama（OpenAI 兼容）", "自定义（OpenAI 兼容）"):
        assert label in llm_form, label
    assert 'id="llm_provider_preset"' in llm_form and "data-llm-provider" in llm_form
    # Model and endpoint are primary fields now, not hidden behind the advanced disclosure.
    advanced_at = llm_form.index('<details class="advanced-settings"')
    assert llm_form.index('id="llm_model"') < advanced_at and llm_form.index('id="llm_base_url"') < advanced_at
    assert 'data-llm-thinking-row' in llm_form and 'data-llm-thinking-row hidden' not in llm_form
    assert '<script src="/static/settings.js" defer></script>' in html
    script = client.get("/static/settings.js")
    assert script.status_code == 200 and "data-llm-provider" in script.text

    # A saved OpenAI-compatible endpoint selects its matching preset; thinking is hidden there.
    settings.llm_base_url = "https://api.openai.com/v1"
    settings.llm_model = "gpt-4o-mini"
    settings.llm_input_price_per_million_cny = 1.08
    settings.llm_output_price_per_million_cny = 4.32
    openai_html = client.get("/settings").text
    openai_form = _form_region(openai_html, "llm")
    assert re.search(r'<option value="openai"[^>]*\bselected\b', openai_form)
    assert 'value="gpt-4o-mini"' in openai_form and 'value="https://api.openai.com/v1"' in openai_form
    assert 'data-llm-thinking-row hidden' in openai_form
    assert "DeepSeek API Key" not in openai_html

    # Any other endpoint is treated as custom and still renders cleanly.
    settings.llm_base_url = "https://gateway.example.edu/v1"
    settings.llm_model = "my-internal-model"
    custom_form = _form_region(client.get("/settings").text, "llm")
    assert re.search(r'<option value="custom"[^>]*\bselected\b', custom_form)
    assert 'value="my-internal-model"' in custom_form and 'value="https://gateway.example.edu/v1"' in custom_form
    assert 'data-llm-thinking-row hidden' in custom_form


def test_llm_advanced_error_opens_pricing_disclosure_without_saving(runtime, client):
    settings = runtime.settings
    settings.llm_base_url = "https://api.openai.com/v1"
    settings.llm_model = "gpt-4o-mini"
    settings.llm_input_price_per_million_cny = 1.08
    resp = client.post(
        "/settings",
        data={"section": "llm", "llm_input_price_per_million_cny": "-1"},
    )
    assert resp.status_code == 422
    llm_form = _form_region(resp.text, "llm")
    assert "模型单价不能为负" in llm_form
    assert '<details class="advanced-settings" open>' in llm_form
    assert 'value="-1"' in llm_form
    assert settings.llm_input_price_per_million_cny == 1.08
