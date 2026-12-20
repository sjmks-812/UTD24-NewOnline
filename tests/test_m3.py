from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select

from app.ai.models import PaperQuickRead
from app.analytics.service import build_overview
from app.catalog.repository import get_journal_by_code
from app.core.config import Settings
from app.core.env_store import save_settings, update_env_file
from app.core.timeutil import utcnow
from app.digest.mailer import SendResult
from app.digest.models import Digest
from app.digest.service import DigestService, latest_completed_week
from app.papers.models import Paper, PaperAuthor
from app.topics.models import TopicRelevance


class FakeMailer:
    def __init__(self, ok=True, error=None):
        self.ok = ok
        self.error = error
        self.configured = True
        self.calls: list[dict] = []

    def is_configured(self) -> bool:
        return self.configured

    def send(self, **kwargs) -> SendResult:
        self.calls.append(kwargs)
        if self.ok:
            return SendResult(ok=True, recipient="reader@example.org")
        return SendResult(ok=False, recipient="reader@example.org", error=self.error or "simulated smtp failure")


def _add_paper(runtime, *, code, doi, title, abstract, authors, online_date):
    now = utcnow()
    with runtime.session() as session:
        journal = get_journal_by_code(session, code)
        assert journal is not None
        paper = Paper(
            dedupe_key=f"doi:{doi}", doi=doi, journal_id=journal.id, title=title, abstract=abstract,
            abstract_source="crossref", has_abstract=True, item_type_raw="journal-article",
            is_research=True, online_date=online_date, online_date_source="crossref:published-online",
            online_date_precision="day", url=f"https://doi.org/{doi}",
            first_seen_at=now, created_at=now, updated_at=now,
        )
        session.add(paper)
        session.flush()
        for i, (name, aff) in enumerate(authors):
            session.add(PaperAuthor(paper_id=paper.id, position=i, display_name=name, affiliation_text=aff))
        session.commit()
        return paper.id


def test_env_store_and_settings_roundtrip(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("# keep me\nUTD_HOST=127.0.0.1\nUTD_LLM_MODEL=old\n", encoding="utf-8")
    update_env_file(env_path, {"UTD_LLM_MODEL": "deepseek-flash", "UTD_LLM_API_KEY": "sk-a b#c"})
    text = env_path.read_text(encoding="utf-8")
    assert "# keep me" in text and "UTD_HOST=127.0.0.1" in text
    assert 'UTD_LLM_MODEL=deepseek-flash' in text
    assert 'UTD_LLM_API_KEY="sk-a b#c"' in text
    assert text.count("UTD_LLM_MODEL=") == 1
    settings = Settings(data_dir=tmp_path / "data", env_file_path=env_path, llm_api_key="", llm_monthly_budget_cny=20)
    saved = save_settings(settings, {"llm_api_key": "sk-test-9876", "llm_monthly_budget_cny": "3.5", "ai_auto_enabled": False})
    assert "llm_monthly_budget_cny" in saved and "ai_auto_enabled" in saved
    assert settings.llm_api_key == "sk-test-9876"
    assert settings.llm_monthly_budget_cny == 3.5 and settings.ai_auto_enabled is False
    assert "UTD_LLM_MONTHLY_BUDGET_CNY=3.5" in env_path.read_text(encoding="utf-8")


def test_settings_page_saves_secret_masked_and_keeps_blank(runtime, client):
    settings = runtime.settings
    resp = client.post(
        "/settings",
        data={"llm_api_key": "sk-super-secret-1234", "llm_monthly_budget_cny": "5", "next_url": "/onboarding"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/onboarding?notice=saved")
    assert settings.llm_api_key == "sk-super-secret-1234"
    assert settings.llm_monthly_budget_cny == 5.0
    assert "UTD_LLM_API_KEY=sk-super-secret-1234" in settings.env_file_path.read_text(encoding="utf-8")
    page = client.get("/settings")
    assert page.status_code == 200
    assert "sk-super-secret-1234" not in page.text
    assert "••••••••1234" in page.text
    # local storage/config paths stay in README, never rendered in the settings UI
    assert str(settings.data_dir) not in page.text
    assert str(settings.env_file_path) not in page.text
    assert ".env" not in page.text and "数据目录" not in page.text and "环境文件" not in page.text
    assert "备份与迁移" in page.text and "高级选项" in page.text and 'id="llm_base_url"' in page.text
    # blank secret field preserves the stored key
    resp2 = client.post("/settings", data={"llm_api_key": "", "llm_model": "deepseek-flash"}, follow_redirects=False)
    assert resp2.status_code == 303
    assert settings.llm_api_key == "sk-super-secret-1234"


def test_test_email_action_and_digest_page(runtime, client):
    fake = FakeMailer()
    runtime.digest.mailer = fake
    runtime.mailer = fake
    runtime.settings.email_smtp_host = "smtp.example.org"
    runtime.settings.email_from = "from@example.org"
    runtime.settings.email_to = "reader@example.org"
    result = client.post("/actions/email/test", follow_redirects=False)
    assert result.status_code == 303 and "notice=email_ok" in result.headers["location"]
    assert len(fake.calls) == 1 and "测试" in fake.calls[0]["subject"]
    page = client.get(result.headers["location"].split("#")[0])
    assert page.status_code == 200 and "测试邮件已发送" in page.text
    assert page.text.count("测试邮件已发送") >= 2  # global notice + inline notice near SMTP fields
    page = client.get("/digests")
    assert page.status_code == 200
    assert "每周主题邮件" in page.text


def test_settings_rejects_email_address_as_smtp_host(runtime, client):
    settings = runtime.settings
    before = settings.email_smtp_host
    resp = client.post(
        "/settings",
        data={"email_smtp_host": "someone@example.com", "next_url": "/settings"},
    )
    assert resp.status_code == 422
    assert "SMTP 主机要填邮件服务器地址" in resp.text
    assert settings.email_smtp_host == before
    # the correct server hostname is accepted
    good = client.post(
        "/settings",
        data={"email_smtp_host": "smtp.qq.com", "next_url": "/settings"},
        follow_redirects=False,
    )
    assert good.status_code == 303
    assert settings.email_smtp_host == "smtp.qq.com"


def test_weekly_digest_grouping_render_send_and_empty(runtime):
    settings = runtime.settings
    settings.email_smtp_host = "smtp.example.org"
    settings.email_from = "from@example.org"
    settings.email_to = "reader@example.org"
    week_start, week_end = date(2026, 12, 7), date(2026, 12, 14)
    p1 = _add_paper(
        runtime, code="mnsc", doi="10.1287/mnsc.2099.1001",
        title="Platform Pricing with Strategic Sellers", abstract="We study platform pricing and marketplace design.",
        authors=[("Alice Zhang", "Tianjin University"), ("Bob Li", "Fudan University")], online_date=date(2026, 12, 9),
    )
    p2 = _add_paper(
        runtime, code="opre", doi="10.1287/opre.2099.1002",
        title="Queueing and Inventory in Healthcare Operations", abstract="We model queueing and inventory.",
        authors=[("Carol Wang", "Tianjin University")], online_date=date(2026, 12, 10),
    )
    topic_a = runtime.topics.create_topic(name="平台运营", description="平台定价、市场设计", include_keywords="platform", push_threshold=80)
    topic_b = runtime.topics.create_topic(name="平台治理", description="平台市场设计与治理", include_keywords="marketplace", push_threshold=80)
    # p1 qualifies in both topics; topic B gives it the highest score. p2 is below threshold.
    now = utcnow()
    with runtime.session() as session:
        session.add_all([
            TopicRelevance(topic_id=topic_a.id, paper_id=p1, score=83, label="high", reason="平台定价", input_hash="x", model="m", prompt_version="p", generated_at=now),
            TopicRelevance(topic_id=topic_b.id, paper_id=p1, score=92, label="high", reason="平台市场设计", input_hash="x", model="m", prompt_version="p", generated_at=now),
            TopicRelevance(topic_id=topic_a.id, paper_id=p2, score=55, label="low", reason="不相关", input_hash="x", model="m", prompt_version="p", generated_at=now),
            PaperQuickRead(paper_id=p1, tldr_zh="研究平台定价与战略卖家。", tags_json=["平台运营"], method_tags_json=["优化"], input_quality="abstract", input_hash="x", model="m", prompt_version="p", generated_at=now),
        ])
        session.commit()

    digest_service = DigestService(settings, runtime.session_factory, mailer=FakeMailer())
    snapshot = digest_service.build_snapshot(week_start, week_end)
    assert snapshot["total_papers"] == 1
    assert len(snapshot["topics"]) == 1 and snapshot["topics"][0]["name"] == "平台治理"
    assert snapshot["topics"][0]["papers"][0]["score"] == 92
    assert snapshot["topics"][0]["papers"][0]["tldr"] == "研究平台定价与战略卖家。"

    fake = FakeMailer()
    digest_service.mailer = fake
    result = digest_service.run_digest(week_start, week_end)
    assert result["status"] == "sent" and result["sent"] is True and result["papers"] == 1
    assert len(fake.calls) == 1
    subject = fake.calls[0]["subject"]
    assert "2026-12-07" in subject and "2026-12-14" in subject
    html = fake.calls[0]["html_body"]
    assert "平台治理" in html and "Platform Pricing" in html and "研究平台定价" in html
    assert "平台运营" not in html.split("平台治理")[0]  # group heading is the best topic only
    with runtime.session() as session:
        digest = session.scalar(select(Digest).where(Digest.week_start == week_start))
        assert digest is not None and digest.status == "sent" and digest.sent_at is not None
        digest_id = digest.id
    again = digest_service.run_digest(week_start, week_end)
    assert again["status"] == "already_sent" and len(fake.calls) == 1
    resent = digest_service.resend(digest_id)
    assert resent["ok"] is True and len(fake.calls) == 2

    # a week with no qualifying papers creates a skipped_empty record and sends nothing
    empty_start = date(2026, 11, 2)
    empty_result = digest_service.run_digest(empty_start, empty_start + timedelta(days=7))
    assert empty_result["status"] == "skipped_empty" and len(fake.calls) == 2


def test_latest_completed_week():
    assert latest_completed_week(date(2026, 12, 19)) == (date(2026, 12, 7), date(2026, 12, 14))
    assert latest_completed_week(date(2026, 12, 14)) == (date(2026, 12, 7), date(2026, 12, 14))


def test_analytics_overview_real_metrics(runtime):
    today = date(2026, 12, 19)
    _add_paper(runtime, code="mnsc", doi="10.1287/mnsc.2099.2001", title="Platform Design and Marketplace Pricing",
               abstract="We model platform pricing.", authors=[("Alice Zhang", "Tianjin University"), ("Bob Li", "Fudan University")], online_date=date(2026, 12, 15))
    _add_paper(runtime, code="opre", doi="10.1287/opre.2099.2002", title="Robust Inventory and Queueing Control",
               abstract="We model robust inventory.", authors=[("Alice Zhang", "Tianjin University"), ("Carol Wang", "Tianjin University")], online_date=date(2026, 12, 16))
    with runtime.session() as session:
        data = build_overview(session, today=today, days=30)
    assert data["total_papers"] == 2 and data["total_authors"] == 3 and data["total_journals"] == 2
    assert data["by_journal"][0]["short_name"] in {"MS", "OR"}
    assert next(j for j in data["by_journal"] if j["short_name"] == "MS")["count"] == 1
    assert data["top_authors"][0]["name"] == "Alice Zhang" and data["top_authors"][0]["count"] == 2
    assert any(a["name"] == "Tianjin University" and a["count"] == 2 for a in data["top_affiliations"])
    assert any(k["term"] == "platform" for k in data["keywords"])
    assert data["by_month"] and sum(m["count"] for m in data["by_month"]) == 2
    assert len(data["network"]["nodes"]) == 3
    assert len(data["network"]["edges"]) >= 2
    assert data["collaboration_pairs"] == 2


def test_analytics_and_exports_web(runtime, client, settings):
    p1 = _add_paper(runtime, code="mnsc", doi="10.1287/mnsc.2099.3001", title="Platform Analytics",
                    abstract="We study platform markets.", authors=[("Alice Zhang", "Tianjin University")], online_date=date(2026, 12, 18))
    p2 = _add_paper(runtime, code="opre", doi="10.1287/opre.2099.3002", title="Inventory Control",
                    abstract="We study inventory.", authors=[("Bob Li", "Fudan University")], online_date=date(2026, 12, 17))
    page = client.get("/analytics")
    assert page.status_code == 200
    assert "期刊发文量排名" in page.text and "作者合作网络" in page.text and "Platform Analytics" not in page.text  # stats only, papers not listed
    assert "关键词" in page.text
    csv_resp = client.get("/export/papers.csv", params={"days": "all"})
    assert csv_resp.status_code == 200 and "text/csv" in csv_resp.headers["content-type"]
    assert "Platform Analytics" in csv_resp.text and "Inventory Control" in csv_resp.text
    bib = client.get("/export/papers.bib", params={"days": "all"})
    assert bib.status_code == 200 and "@article{" in bib.text and "Platform Analytics" in bib.text
    filtered = client.get("/export/papers.csv", params={"days": "all", "q": "Platform"})
    assert "Platform Analytics" in filtered.text and "Inventory Control" not in filtered.text
    # search, save and unread filters in the main list
    assert "Platform Analytics" in client.get("/?q=platform&days=all").text
    assert "Inventory Control" not in client.get("/?q=platform&days=all").text
    assert "Platform Analytics" in client.get("/?q=Alice&days=all").text
    save = client.post(f"/papers/{p1}/save", data={"is_saved": 1, "next_url": "/"}, follow_redirects=False)
    assert save.status_code == 303
    saved_page = client.get("/?saved=true&days=all")
    assert "Platform Analytics" in saved_page.text and "Inventory Control" not in saved_page.text
    read = client.post(f"/papers/{p2}/read", data={"is_read": 1, "next_url": "/"}, follow_redirects=False)
    assert read.status_code == 303
    unread_page = client.get("/?unread=true&days=all")
    assert "Platform Analytics" in unread_page.text and "Inventory Control" not in unread_page.text


def test_api_topics_and_read_save_roundtrip(client, runtime):
    created = client.post("/api/v1/topics", json={
        "name": "平台运营", "description": "平台定价与治理",
        "include_keywords": ["platform", "marketplace"], "exclude_keywords": ["call for papers"], "push_threshold": 80,
    })
    assert created.status_code == 200
    topic = created.json()
    assert topic["id"] > 0 and topic["stats"]["matched"] == 0
    listing = client.get("/api/v1/topics")
    assert listing.status_code == 200 and len(listing.json()["items"]) == 1
    updated = client.patch(f"/api/v1/topics/{topic['id']}", json={"push_threshold": 70})
    assert updated.status_code == 200 and updated.json()["push_threshold"] == 70
    bad = client.post("/api/v1/topics", json={"name": "bad", "include_keywords": []})
    assert bad.status_code == 422
    # insert a paper matching the topic, then list via topic filter
    p = _add_paper(runtime, code="mnsc", doi="10.1287/mnsc.2099.4001", title="Platform Markets", abstract="Platform pricing.",
                   authors=[("Alice Zhang", "Tianjin University")], online_date=date(2026, 12, 18))
    runtime.topics.rebuild_matches(topic_id=topic["id"])
    filtered = client.get("/api/v1/papers", params={"topic": topic["id"], "days": "all"})
    assert filtered.status_code == 200 and filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["id"] == p
    assert client.post(f"/api/v1/papers/{p}/read").json()["read"] is True
    assert client.get(f"/api/v1/papers/{p}").json()["read"] is True
    assert client.delete(f"/api/v1/papers/{p}/read").json()["read"] is False
    assert client.post(f"/api/v1/papers/{p}/save").json()["saved"] is True
    assert client.get("/api/v1/usage").json()["configured"] is False
    deep = client.post(f"/api/v1/papers/{p}/deep-read")
    assert deep.status_code == 409  # no API key configured
    deleted = client.delete(f"/api/v1/topics/{topic['id']}")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True


def test_saved_favorites_page_and_inplace_read_save_json(client, runtime):
    # An older paper must still appear in /saved: favorites use the full backfilled window.
    old_id = _add_paper(runtime, code="mnsc", doi="10.1287/mnsc.2099.5001", title="Saved Older Platform Paper",
                        abstract="Saved for later.", authors=[("Alice Zhang", "Tianjin University")],
                        online_date=date(2026, 8, 1))
    recent_id = _add_paper(runtime, code="opre", doi="10.1287/opre.2099.5002", title="Fresh Inventory Paper",
                           abstract="Not saved yet.", authors=[("Bob Li", "Fudan University")],
                           online_date=date(2026, 12, 18))
    empty = client.get("/saved")
    assert empty.status_code == 200 and "收藏夹还是空的" in empty.text
    assert 'href="/saved"' in empty.text and "收藏夹" in empty.text
    # save the old paper using the normal no-JS form path (redirect)
    form_save = client.post(f"/papers/{old_id}/save", data={"is_saved": 1, "next_url": "/saved"}, follow_redirects=False)
    assert form_save.status_code == 303 and form_save.headers["location"] == "/saved"
    saved = client.get("/saved")
    assert saved.status_code == 200
    assert "我的收藏" not in saved.text  # favorites view has its own focused layout, not the home dashboard
    assert "收藏夹" in saved.text and "Saved Older Platform Paper" in saved.text
    assert "Fresh Inventory Paper" not in saved.text
    assert "全部收藏" in saved.text and "浏览论文" in saved.text
    # global home-dashboard blocks must not leak into the focused favorites view
    for global_label in ("收录研究论文", "今日新上线", "AI 已速判", "数据最近成功同步", "候选主题", "搜索 / 筛选"):
        assert global_label not in saved.text, global_label
    assert "仅统计收藏夹内论文" in saved.text and "来自 1 本期刊" in saved.text
    # saved-view export links must carry saved=true and the all-time window
    assert "/export/papers.csv?saved=true&amp;days=all&amp;include_non_research=true" in saved.text
    # fetch read/save endpoints return JSON and update both counters without redirecting
    headers = {"X-Requested-With": "fetch", "Accept": "application/json"}
    saved2 = client.post(f"/papers/{recent_id}/save", data={"is_saved": 1}, headers=headers)
    assert saved2.status_code == 200
    payload = saved2.json()
    assert payload["ok"] is True and payload["saved"] is True and payload["read"] is False
    assert payload["saved_count"] == 2 and isinstance(payload["unread_count"], int)
    read = client.post(f"/papers/{recent_id}/read", data={"is_read": 1}, headers=headers)
    assert read.status_code == 200
    read_payload = read.json()
    assert read_payload["read"] is True and read_payload["saved"] is True
    assert read_payload["unread_count"] == payload["unread_count"] - 1
    assert read_payload["saved_unread"] == 1 and read_payload["saved_read"] == 1
    read_tab = client.get("/saved?status=read")
    assert "Fresh Inventory Paper" in read_tab.text and "Saved Older Platform Paper" not in read_tab.text
    unread_tab = client.get("/saved?status=unread")
    assert "Saved Older Platform Paper" in unread_tab.text and "Fresh Inventory Paper" not in unread_tab.text
    read_export = client.get("/export/papers.csv", params={"saved": "true", "days": "all", "include_non_research": "true", "read_only": "true"})
    assert "Fresh Inventory Paper" in read_export.text and "Saved Older Platform Paper" not in read_export.text
    unsave = client.post(f"/papers/{recent_id}/save", data={"is_saved": 0}, headers=headers)
    payload2 = unsave.json()
    assert payload2["saved"] is False and payload2["read"] is True and payload2["saved_count"] == 1
    assert payload2["saved_unread"] == 1 and payload2["saved_read"] == 0
    unread = client.post(f"/papers/{recent_id}/read", data={"is_read": 0}, headers=headers)
    assert unread.json()["read"] is False and unread.json()["unread_count"] == payload["unread_count"]
    missing = client.post("/papers/999999/save", data={"is_saved": 1}, headers=headers)
    assert missing.status_code == 404 and missing.json()["ok"] is False
    # after unsaving the fresh paper, /saved contains only the old saved one
    saved_again = client.get("/saved")
    assert "Saved Older Platform Paper" in saved_again.text and "Fresh Inventory Paper" not in saved_again.text
    # vanilla read/save forms still redirect for clients without JavaScript
    fallback = client.post(f"/papers/{recent_id}/read", data={"is_read": 1, "next_url": "/"}, follow_redirects=False)
    assert fallback.status_code == 303 and fallback.headers["location"] == "/"
    js = client.get("/static/app.js")
    assert js.status_code == 200 and "libraryInfo" in js.text and "data-saved-view" not in js.text
