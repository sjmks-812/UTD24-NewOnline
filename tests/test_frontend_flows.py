from __future__ import annotations

from datetime import timedelta

from app.ai.models import PaperQuickRead
from app.catalog.repository import get_journal_by_code
from app.core.timeutil import local_today, utcnow
from app.library.models import PaperUserState
from app.papers.models import Paper, PaperAuthor
from app.topics.models import TopicRelevance


def _paper(runtime, *, doi: str, title: str, online_date, code: str = "mnsc", authors=("Alice Zhang", "Bob Li")) -> int:
    now = utcnow()
    with runtime.session() as session:
        journal = get_journal_by_code(session, code)
        assert journal is not None
        paper = Paper(
            dedupe_key=f"doi:{doi}",
            doi=doi,
            journal_id=journal.id,
            title=title,
            abstract=f"{title}: we study platform design and strategic sellers and derive optimal mechanisms.",
            abstract_source="crossref",
            has_abstract=True,
            item_type_raw="journal-article",
            is_research=True,
            online_date=online_date,
            online_date_source="crossref:published-online",
            online_date_precision="day",
            url=f"https://doi.org/{doi}",
            first_seen_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(paper)
        session.flush()
        for position, name in enumerate(authors):
            session.add(PaperAuthor(paper_id=paper.id, position=position, display_name=name))
        session.commit()
        return paper.id


def _quick(runtime, paper_id: int, *, score: int = 88, topic_id: int, tldr: str = "研究平台机制设计，并给出最优机制。") -> None:
    now = utcnow()
    with runtime.session() as session:
        session.add(
            PaperQuickRead(
                paper_id=paper_id,
                tldr_zh=tldr,
                tags_json=["平台运营"],
                method_tags_json=["机制设计"],
                input_quality="abstract",
                input_hash=f"hash-{paper_id}",
                model="fake-model",
                prompt_version="quick_v1",
                generated_at=now,
            )
        )
        session.add(
            TopicRelevance(
                topic_id=topic_id,
                paper_id=paper_id,
                score=score,
                label="high" if score >= 80 else ("medium" if score >= 60 else "low"),
                reason="摘要研究平台设计与战略卖家，和主题高度相关。",
                input_hash="old",
                model="fake-model",
                prompt_version="quick_v1",
                generated_at=now,
            )
        )
        session.commit()


def _seed_queue(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    today = local_today(settings.timezone)
    topic = runtime.topics.create_topic(
        name="平台运营与数字经济",
        description="关注平台、双边市场与机制设计。",
        include_keywords="platform",
        exclude_keywords="call for papers",
        push_threshold=80,
    )
    recent_high = _paper(runtime, doi="10.1287/mnsc.2099.7001", title="Recent High Platform Design", online_date=today - timedelta(days=1))
    old_high = _paper(runtime, doi="10.1287/mnsc.2099.7002", title="Older High Platform Mechanism", online_date=today - timedelta(days=50))
    recent_low = _paper(runtime, doi="10.1287/mnsc.2099.7003", title="Recent Low Platform Noise", online_date=today - timedelta(days=2))
    read_high = _paper(runtime, doi="10.1287/mnsc.2099.7004", title="Already Read High Platform", online_date=today - timedelta(days=3))
    today_plain = _paper(runtime, doi="10.1287/opre.2099.7005", title="Brand New Queueing Today", online_date=today, code="opre")
    _quick(runtime, recent_high, score=91, topic_id=topic.id, tldr="研究平台机制设计，并给出最优合同。")
    _quick(runtime, old_high, score=86, topic_id=topic.id, tldr="研究平台双边市场的准入机制。")
    _quick(runtime, recent_low, score=22, topic_id=topic.id, tldr="与平台主题只有宽泛关联。")
    _quick(runtime, read_high, score=84, topic_id=topic.id, tldr="平台治理与战略卖家。")
    runtime.library.set_read(read_high, True)
    return {
        "topic": topic,
        "recent_high": recent_high,
        "old_high": old_high,
        "recent_low": recent_low,
        "read_high": read_high,
        "today_plain": today_plain,
    }


def test_home_defaults_to_unread_recommended_queue_with_compact_cards(client, runtime):
    _seed_queue(runtime)
    page = client.get("/")
    assert page.status_code == 200
    text = page.text
    assert "为你推荐" in text
    assert 'aria-current="page"' in text and "近 30 天" in text
    # Default landing is the actionable queue, not four dashboard stat cards / a full filter panel.
    assert "Recent High Platform Design" in text
    assert "Older High Platform Mechanism" not in text  # outside the default 30-day window
    assert "Recent Low Platform Noise" not in text  # below threshold
    assert "Already Read High Platform" not in text  # already read
    assert "研究平台机制设计，并给出最优合同。" in text
    assert "相关度" in text and "91" in text
    # Abstract/authors/reasons are disclosed on demand, while quick actions sit beside the title.
    assert '<details class="paper-expand">' in text
    assert 'class="paper-title-row"' in text and "quick-btn" in text
    # AI tags stay visible on every card that has them; they are not hidden inside the disclosure.
    assert '<div class="paper-tag-row" aria-label="AI 标签">' in text
    tag_row = text[text.index('<div class="paper-tag-row"') : text.index("</div>", text.index('<div class="paper-tag-row"'))]
    assert "平台运营" in tag_row and "机制设计" in tag_row
    assert text.index("paper-tag-row") < text.index('<details class="paper-expand">')
    assert "AI 标签" not in text[text.index('<details class="paper-expand">') : text.index("</details>", text.index('<details class="paper-expand">'))]
    assert 'class="stat-grid"' not in text
    assert "共 <strong data-count=\"total\">1</strong> 篇达标推荐" in text
    # Time switch reveals the older recommended paper.
    all_time = client.get("/?view=recommended&days=all")
    assert "Recent High Platform Design" in all_time.text
    assert "Older High Platform Mechanism" in all_time.text


def test_home_all_today_and_search_views(client, runtime):
    _seed_queue(runtime)
    all_page = client.get("/?view=all")
    assert all_page.status_code == 200
    # All means the full archive, not a hidden 30-day slice.
    for title in [
        "Recent High Platform Design",
        "Older High Platform Mechanism",
        "Recent Low Platform Noise",
        "Already Read High Platform",
        "Brand New Queueing Today",
    ]:
        assert title in all_page.text
    assert "全部已回溯" in all_page.text
    today_page = client.get("/?view=today")
    assert "Brand New Queueing Today" in today_page.text
    assert "Recent High Platform Design" not in today_page.text
    # Search remains on the paper page and covers the whole archive.
    search = client.get("/?q=Older High")
    assert search.status_code == 200
    assert "Older High Platform Mechanism" in search.text
    assert "Recent High Platform Design" not in search.text
    assert "搜索“Older High”" in search.text
    # Legacy filter URLs still work.
    legacy = client.get("/?journal=opre&days=7")
    assert "Brand New Queueing Today" in legacy.text
    assert "Recent High Platform Design" not in legacy.text


def test_low_score_queue_lists_only_unread_low_candidates(client, runtime):
    _seed_queue(runtime)
    low = client.get("/?view=low")
    assert low.status_code == 200
    assert "低分候选" in low.text
    assert "Recent Low Platform Noise" in low.text
    assert "Recent High Platform Design" not in low.text
    assert "Already Read High Platform" not in low.text
    assert 'id="batch-read-form"' in low.text
    assert 'class="batch-check"' in low.text and 'form="batch-read-form"' in low.text
    assert "标为已读并移出" in low.text
    assert '<span data-count="total">1</span> 篇待清理' in low.text
    all_view = client.get("/?view=all")
    assert '低分候选 <strong data-count="queue-low">1</strong> 篇待清理' in all_view.text


def test_batch_read_json_clears_low_queue_and_updates_counts(client, runtime):
    ids = _seed_queue(runtime)
    headers = {"X-Requested-With": "fetch", "Accept": "application/json"}
    resp = client.post(
        "/papers/batch-read",
        data={"paper_ids": [str(ids["recent_low"]), str(ids["recent_low"]), "999999"], "is_read": "1", "next_url": "/?view=low"},
        headers=headers,
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True and payload["updated"] == 1 and payload["read"] is True
    assert payload["queue_low"] == 0
    assert payload["unread_count"] == 3  # four unread seeded, one marked read
    with runtime.session() as session:
        state = session.get(PaperUserState, ids["recent_low"])
        assert state is not None and state.read_at is not None
    low_after = client.get("/?view=low")
    assert "Recent Low Platform Noise" not in low_after.text
    assert "低分候选已经清理完" in low_after.text


def test_batch_read_no_js_redirect_fallback(client, runtime):
    ids = _seed_queue(runtime)
    resp = client.post(
        "/papers/batch-read",
        data={"paper_ids": [str(ids["recent_low"])], "is_read": "1", "next_url": "/?view=low"},
        follow_redirects=False,
    )
    assert resp.status_code == 303 and resp.headers["location"] == "/?view=low"


def test_primary_nav_moves_utilities_to_more_and_renames_analytics(client, runtime):
    page = client.get("/")
    text = page.text
    assert ">论文</a>" in text and ">收藏夹</a>" in text and ">主题与推送</a>" in text and ">统计分析</a>" in text
    assert "检索统计" not in text
    assert "每周邮件" in text and "AI 用量与预算" in text and "运行状态" in text and "设置" in text
    assert 'class="nav-more"' in text
    # The "more" affordance is a stroke-drawn chevron, not a tiny baseline glyph.
    assert '更多<svg class="nav-caret"' in text and "<svg class=\"filter-drawer-caret\"" in text
    assert "⌄" not in text
    analytics = client.get("/analytics")
    assert analytics.status_code == 200 and "统计分析" in analytics.text and "检索、排名与统计" not in analytics.text
    status = client.get("/status")
    assert 'class="nav-more" open' in status.text


def test_onboarding_progress_badge_shows_then_disappears_when_complete(client, runtime):
    fresh = client.get("/")
    assert "onboarding-chip" in fresh.text and "开始使用" in fresh.text and "0/4" in fresh.text
    _seed_queue(runtime)
    runtime.settings.email_smtp_host = "smtp.example.org"
    runtime.settings.email_from = "from@example.org"
    runtime.settings.email_to = "reader@example.org"
    complete = client.get("/")
    assert "onboarding-chip" not in complete.text
    assert "开始使用" not in complete.text
    # The help entry stays available inside "more" after completion.
    assert 'href="/onboarding"' in complete.text


def test_recommended_requires_active_topic_and_ai_key(client, runtime):
    settings = runtime.settings
    settings.llm_api_key = ""
    today = local_today(settings.timezone)
    _paper(runtime, doi="10.1287/mnsc.2099.7100", title="Fresh Without AI", online_date=today)
    page = client.get("/")
    assert page.status_code == 200 and "全部论文" in page.text
    assert "为你推荐" in page.text and "Fresh Without AI" in page.text
    runtime.settings.llm_api_key = "sk-test"
    runtime.topics.create_topic(name="平台", include_keywords="platform", push_threshold=80)
    recommended = client.get("/?view=recommended")
    assert "推荐队列还没准备好" not in recommended.text
    # An explicit recommended view with no matches offers a path to the archive.
    assert "推荐队列清空了" in recommended.text or "没有" in recommended.text
