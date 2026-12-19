from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.ai.deepseek import LLMResult
from app.ai.errors import AIResponseError
from app.ai.models import AICall, PaperDeepRead, PaperQuickRead
from app.ai.service import AIService, month_bounds
from app.catalog.repository import get_journal_by_code
from app.core.timeutil import local_today, utcnow
from app.jobs.handlers import JobHandlers
from app.jobs.worker import Worker
from app.papers.models import Paper, PaperAuthor
from app.topics.models import TopicPaperMatch, TopicRelevance
from app.topics.rules import evaluate_rules, parse_keywords
from app.topics.service import TopicService, TopicValidationError


class FakeLLM:
    def __init__(self, responder=None, *, error=None, prompt_tokens=120, completion_tokens=40):
        self.responder = responder
        self.error = error
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.calls: list[dict] = []

    async def chat_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        content = self.responder(kwargs) if callable(self.responder) else (self.responder or "{}")
        return LLMResult(
            content=content,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            request_id=f"req-{len(self.calls)}",
            model="fake-model",
            finish_reason="stop",
        )


def _insert_paper(runtime, settings=None, *, code="mnsc", doi="10.1287/mnsc.2099.77777",
                  title="Platform Design with Strategic Sellers", abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.") -> int:
    settings = settings or runtime.settings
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


def test_parse_keywords_and_rule_semantics():
    assert parse_keywords("Platform, platform\nTwo-sided market；supply chain;") == ["Platform", "Two-sided market", "supply chain"]
    include = ["platform", "marketplace"]
    exclude = ["call for papers"]
    hit = evaluate_rules(title="A Platform Study", abstract=None, include_keywords=include, exclude_keywords=exclude)
    assert hit.passed and hit.matched_terms == ("platform",)
    assert not evaluate_rules(title="A Platform Study", abstract="Call for Papers for special issue", include_keywords=include, exclude_keywords=exclude).passed
    assert not evaluate_rules(title="Something else", abstract=None, include_keywords=include, exclude_keywords=exclude).passed
    assert not evaluate_rules(title="platform", abstract=None, include_keywords=[], exclude_keywords=[]).passed


def _fake_quick_content(topic_id: int, score: int = 86) -> str:
    return json.dumps(
        {
            "tldr_zh": "文章研究平台与战略卖家的交互，并给出最优机制设计。",
            "tags": ["平台运营", "机制设计"],
            "method_tags": ["优化", "博弈/机制设计"],
            "input_quality": "abstract",
            "topics": [{"topic_id": topic_id, "score": score, "reason": "摘要中的 platform design 与 strategic sellers 直接对应主题。"}],
        },
        ensure_ascii=False,
    )


def _fake_deep_content() -> str:
    return json.dumps(
        {
            "summary": "研究平台设计问题。",
            "research_question": "平台如何设计机制以应对战略卖家？",
            "motivation": "摘要未详述。",
            "method_model": "优化/机制设计（摘要提及 optimal mechanisms）。",
            "data_or_experiment": "摘要未提及。",
            "main_findings": "给出最优机制。",
            "contributions": "为平台设计提供机制设计视角。",
            "related_topics": "平台运营、定价、机制设计。",
            "unknowns_from_abstract": ["具体模型假设", "求解方法与数值实验"],
            "evidence_quotes": ["derive optimal mechanisms"],
        },
        ensure_ascii=False,
    )


def test_topic_create_update_rebuild_and_invalidation(runtime):
    runtime.settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime)
    _insert_paper(runtime, runtime.settings, doi="10.1287/mnsc.2099.77778", title="Supply Chain Risk and Inventory", abstract="We model supply chain risk and inventory decisions.")
    topics: TopicService = runtime.topics
    with pytest.raises(TopicValidationError):
        topics.create_topic(name="Empty", include_keywords=[])
    topic = topics.create_topic(
        name="平台运营", description="关注平台/双边市场中的定价、准入、竞争与治理。",
        include_keywords="platform\nmarketplace", exclude_keywords="call for papers", push_threshold=80,
    )
    assert topic.id > 0
    with runtime.session() as session:
        matches = list(session.scalars(select(TopicPaperMatch).where(TopicPaperMatch.topic_id == topic.id)).all())
        assert [m.paper_id for m in matches] == [paper_id]
        stats = topics.stats_for_topic(session, session.get(type(topic), topic.id))
        assert stats.matched == 1 and stats.assessed == 0

    # simulate an AI result, then change the description -> relevance should be invalidated
    with runtime.session() as session:
        session.add(TopicRelevance(topic_id=topic.id, paper_id=paper_id, score=85, label="high", reason="old", input_hash="old", model="m", prompt_version="p", generated_at=utcnow()))
        session.add(PaperQuickRead(paper_id=paper_id, tldr_zh="old", tags_json=[], method_tags_json=[], input_quality="abstract", input_hash="old", model="m", prompt_version="p", generated_at=utcnow()))
        session.commit()
    updated = topics.update_topic(topic.id, description="只关注医疗运营与排队系统。")
    assert updated.relevance_hash != topic.relevance_hash
    with runtime.session() as session:
        assert session.scalar(select(func.count(TopicRelevance.paper_id)).where(TopicRelevance.topic_id == topic.id)) == 0
        assert session.get(PaperQuickRead, paper_id) is None
        # keyword rules are unchanged by a description edit, so the candidate match remains;
        # only the now-stale AI results were invalidated.
        assert session.scalar(select(func.count(TopicPaperMatch.paper_id)).where(TopicPaperMatch.topic_id == topic.id)) == 1

    # keyword-only change rebuilds matches
    topics.update_topic(topic.id, include_keywords="supply chain", description="只关注医疗运营与排队系统。")
    with runtime.session() as session:
        matches = list(session.scalars(select(TopicPaperMatch).where(TopicPaperMatch.topic_id == topic.id)).all())
        assert len(matches) == 1 and matches[0].paper_id != paper_id


async def _run_jobs(runtime, settings, max_jobs: int = 20) -> int:
    handlers = JobHandlers(
        settings, runtime.session_factory, runtime.ingestion,
        topic_service=runtime.topics, ai_service=runtime.ai,
    ).mapping()
    worker = Worker(runtime.queue, handlers, settings)
    return await worker.run_until_idle(max_jobs=max_jobs)


async def test_quick_review_worker_cache_and_budget_ledger(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings)
    topic = runtime.topics.create_topic(
        name="平台运营", description="关注平台/双边市场中的定价、准入、竞争与治理。",
        include_keywords="platform\nmarketplace", exclude_keywords="", push_threshold=80,
    )
    fake = FakeLLM(lambda kwargs: _fake_quick_content(topic.id))
    runtime.ai.llm = fake
    queued = runtime.ai.enqueue_pending_quick_reviews()
    assert queued["enqueued"] == 1
    # idempotent fan-out: same job key is not duplicated
    again = runtime.ai.enqueue_pending_quick_reviews()
    assert again["enqueued"] == 0
    processed = await _run_jobs(runtime, settings)
    assert processed == 1
    with runtime.session() as session:
        quick = session.get(PaperQuickRead, paper_id)
        assert quick is not None
        assert quick.tldr_zh.startswith("文章研究平台")
        assert quick.tags_json == ["平台运营", "机制设计"]
        row = session.get(TopicRelevance, (topic.id, paper_id))
        assert row is not None and row.score == 86 and row.label == "high"
        assert "platform design" in row.reason
        calls = list(session.scalars(select(AICall)).all())
        assert len(calls) == 1 and calls[0].status == "succeeded"
        assert calls[0].estimated_cost_micros > 0
    assert len(fake.calls) == 1
    usage = runtime.ai.usage_summary()
    assert usage.calls_succeeded == 1 and usage.spent_micros == calls[0].estimated_cost_micros
    assert usage.reserved_micros == 0 and usage.spent_cny > 0

    # fully cached -> no new job and no new model call
    cached = runtime.ai.enqueue_pending_quick_reviews()
    assert cached["enqueued"] == 0 and cached["cached"] == 1
    result = await runtime.ai.review_paper_quick(paper_id)
    assert result["status"] == "cached"
    assert len(fake.calls) == 1


async def test_quick_review_invalid_output_records_cost_and_does_not_save(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings)
    runtime.topics.create_topic(
        name="平台运营", description="平台定价", include_keywords="platform", push_threshold=80
    )
    fake = FakeLLM('{"tldr_zh":"only tldr","topics":[]}', prompt_tokens=50, completion_tokens=10)
    ai = AIService(settings, runtime.session_factory, queue=runtime.queue, llm=fake)
    with pytest.raises(AIResponseError):
        await ai.review_paper_quick(paper_id)
    with runtime.session() as session:
        assert session.get(PaperQuickRead, paper_id) is None
        call = session.scalar(select(AICall).order_by(AICall.id.desc()))
        assert call is not None and call.status == "failed" and "topic_ids mismatch" in (call.error_code or "")
        assert call.estimated_cost_micros > 0 and call.prompt_tokens == 50
    usage = ai.usage_summary()
    assert usage.calls_failed == 1 and usage.spent_micros > 0


async def test_budget_cap_defers_job_without_spending_attempt(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    settings.llm_monthly_budget_cny = 0.0
    paper_id = _insert_paper(runtime, settings)
    topic = runtime.topics.create_topic(
        name="平台运营", description="平台定价", include_keywords="platform", push_threshold=80
    )
    runtime.ai.llm = FakeLLM(lambda kwargs: _fake_quick_content(topic.id))
    runtime.queue.enqueue("quick_review", {"paper_id": paper_id, "input_hash": "old"}, idempotency_key="quick-budget-test")
    processed = await _run_jobs(runtime, settings)
    assert processed == 1
    job = runtime.queue.get(1)
    # job was re-queued (deferred) without consuming an attempt
    assert job is not None and job.status == "queued" and job.attempts == 0
    assert "预算" in (job.last_error or "")
    assert job.available_at.replace(tzinfo=timezone.utc) > utcnow()
    with runtime.session() as session:
        assert session.get(PaperQuickRead, paper_id) is None
        assert session.scalar(select(func.count(AICall.id))) == 0
    assert runtime.ai.llm.calls == []


def test_month_bounds_in_asia_shanghai():
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 31, 23, 30, tzinfo=tz)
    start, end = month_bounds("Asia/Shanghai", now)
    assert start == datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 31, 16, 0, tzinfo=timezone.utc)


async def test_deep_read_on_demand_cached_and_does_not_use_missing_key_as_success(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    paper_id = _insert_paper(runtime, settings)
    fake = FakeLLM(_fake_deep_content(), prompt_tokens=200, completion_tokens=100)
    runtime.ai.llm = fake
    job, created = runtime.ai.enqueue_deep_read(paper_id)
    assert created is True and job.type == "deep_read"
    processed = await _run_jobs(runtime, settings)
    assert processed == 1
    with runtime.session() as session:
        row = session.get(PaperDeepRead, (paper_id, "modeling_abstract_v1"))
        assert row is not None
        assert row.result_json["summary"] == "研究平台设计问题。"
        assert row.result_json["evidence_quotes"] == ["derive optimal mechanisms"]
        call = session.scalar(select(AICall))
        assert call is not None and call.kind == "deep" and call.status == "succeeded"
    assert len(fake.calls) == 1
    result = await runtime.ai.review_deep_read(paper_id)
    assert result["status"] == "cached"
    assert len(fake.calls) == 1
    job2, created2 = runtime.ai.enqueue_deep_read(paper_id)
    assert created2 is False and job2.id == job.id


def test_ai_service_without_key_marks_not_configured(runtime):
    settings = runtime.settings
    settings.llm_api_key = ""
    assert runtime.ai.configured is False
    assert runtime.ai.enqueue_pending_quick_reviews()["reason"] == "llm_api_key_not_configured"
