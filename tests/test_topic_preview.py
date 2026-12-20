"""F2 (topic impact preview + explicit evaluation) and F4 (deep-read JSON API) tests.

Everything here runs against the real FastAPI app with an isolated SQLite DB and
never calls a real LLM / network service: AI is either not enqueued, or executed
by the in-process Worker with a local FakeLLM.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.ai.deepseek import LLMResult
from app.ai.errors import LLMError
from app.ai.models import AICall, PaperDeepRead, PaperQuickRead
from app.ai.planning import (
    NEW_TOPIC_PLACEHOLDER_ID,
    estimate_quick_review_cost_micros,
    plan_topic_impact,
)
from app.ai.service import MICROS_PER_CNY
from app.catalog.repository import get_journal_by_code
from app.core.timeutil import local_today, utcnow
from app.jobs.handlers import JobHandlers
from app.jobs.models import Job
from app.jobs.worker import Worker
from app.papers.models import Paper, PaperAuthor
from app.papers.repository import get_paper
from app.topics.models import Topic, TopicPaperMatch, TopicRelevance
from app.topics.service import TopicValidationError
from app.web.topic_routes import paper_deep_context

JSON_HEADERS = {"Accept": "application/json", "X-Requested-With": "fetch"}
DEEP_TEMPLATE = "modeling_abstract_v1"


# --------------------------------------------------------------------------- helpers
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


def _insert_paper(runtime, *, doi, title, abstract, code="mnsc") -> int:
    settings = runtime.settings
    now = utcnow()
    with runtime.session() as session:
        journal = get_journal_by_code(session, code)
        assert journal is not None
        paper = Paper(
            dedupe_key=f"doi:{doi}",
            doi=doi,
            journal_id=journal.id,
            title=title,
            abstract=abstract,
            abstract_source="crossref",
            has_abstract=bool(abstract),
            item_type_raw="journal-article",
            is_research=True,
            online_date=local_today(settings.timezone) - timedelta(days=1),
            online_date_source="crossref:published-online",
            online_date_precision="day",
            url=f"https://doi.org/{doi}",
            first_seen_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(paper)
        session.flush()
        session.add(PaperAuthor(paper_id=paper.id, position=0, display_name="Alice Zhang"))
        session.commit()
        return paper.id


def _quick_answer(kwargs):
    """Build a valid quick-review JSON covering every topic id in the prompt."""

    user = kwargs.get("user", "")
    ids = sorted({int(m) for m in re.findall(r"topic_id=(\d+)", user)})
    return json.dumps(
        {
            "tldr_zh": "文章研究平台与战略卖家的交互，并给出最优机制设计。",
            "tags": ["平台运营", "机制设计"],
            "method_tags": ["优化", "博弈/机制设计"],
            "input_quality": "abstract",
            "topics": [
                {
                    "topic_id": tid,
                    "score": 86,
                    "reason": "摘要中的 platform design 与 strategic sellers 直接对应主题。",
                }
                for tid in ids
            ],
        },
        ensure_ascii=False,
    )


def _deep_answer() -> str:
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


async def _run_jobs(runtime, settings, max_jobs: int = 20) -> int:
    handlers = JobHandlers(
        settings,
        runtime.session_factory,
        runtime.ingestion,
        topic_service=runtime.topics,
        ai_service=runtime.ai,
    ).mapping()
    worker = Worker(runtime.queue, handlers, settings)
    return await worker.run_until_idle(max_jobs=max_jobs)


def _jobs(runtime, job_type: str | None = None) -> list[Job]:
    with runtime.session() as session:
        stmt = select(Job).order_by(Job.id)
        if job_type is not None:
            stmt = stmt.where(Job.type == job_type)
        return list(session.scalars(stmt).all())


def _counts(runtime) -> dict[str, int]:
    with runtime.session() as session:
        return {
            "topics": int(session.scalar(select(func.count(Topic.id))) or 0),
            "matches": int(session.scalar(select(func.count(TopicPaperMatch.paper_id))) or 0),
            "quick_reads": int(session.scalar(select(func.count(PaperQuickRead.paper_id))) or 0),
            "relevance": int(session.scalar(select(func.count(TopicRelevance.paper_id))) or 0),
            "jobs": int(session.scalar(select(func.count(Job.id))) or 0),
            "deep_reads": int(session.scalar(select(func.count(PaperDeepRead.paper_id))) or 0),
        }


def _deep_ctx(runtime, paper_id: int) -> dict:
    with runtime.session() as session:
        paper = get_paper(session, paper_id)
        assert paper is not None
        return paper_deep_context(runtime, session, paper)


# =========================================================================== F2: planning
def test_planning_new_topic_matches_pending_cost_and_is_read_only(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9001",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.",
    )
    p2 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9002",
        title="Platform Competition and Pricing",
        abstract="We model platform competition and pricing decisions.",
    )
    p3 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9003",
        title="Supply Chain Risk and Inventory",
        abstract="We model supply chain risk and inventory decisions.",
    )

    # Same validation as TopicService.create_topic, but read-only.
    with pytest.raises(TopicValidationError):
        plan_topic_impact(runtime, topic_id=None, name="", include_keywords="platform")
    with pytest.raises(TopicValidationError):
        plan_topic_impact(runtime, topic_id=None, name="空关键词", include_keywords="")
    with pytest.raises(TopicValidationError):
        plan_topic_impact(runtime, topic_id=None, name="未知期刊", include_keywords="platform", journal_codes=["nope"])
    with pytest.raises(TopicValidationError):
        plan_topic_impact(runtime, topic_id=99999, name="不存在", include_keywords="platform")

    name = "平台运营"
    description = "关注平台/双边市场中的定价、准入、竞争与治理。"
    plan = plan_topic_impact(
        runtime,
        topic_id=None,
        name=name,
        description=description,
        include_keywords="platform\nmarketplace",
        exclude_keywords="call for papers",
        push_threshold=80,
        is_active=True,
        journal_codes=[],
    )
    assert plan.topic_id is None
    assert plan.matched == 2
    assert plan.newly_pending == 2
    assert plan.invalidated == 2  # create -> force_invalidate=True over all new matches
    assert plan.matched_paper_ids == tuple(sorted([p1, p2]))
    assert plan.pending_paper_ids == tuple(sorted([p1, p2]))
    assert plan.ai_configured is True
    assert plan.auto_enabled is True
    assert plan.estimated_cost_micros > 0
    assert plan.estimated_cost_cny == pytest.approx(plan.estimated_cost_micros / MICROS_PER_CNY, abs=1e-4)
    # rounded *up* to 4 decimals: the shown upper bound never understates the raw estimate
    assert plan.estimated_cost_cny >= plan.estimated_cost_micros / MICROS_PER_CNY
    assert plan.remaining_budget_cny == pytest.approx(20.0, abs=1e-6)
    assert plan.warnings == ()
    assert "保存规则本身不会调用 AI" in plan.estimate_note
    payload = plan.as_dict()
    assert payload["ok"] is True and payload["matched"] == 2 and payload["newly_pending"] == 2
    for key in (
        "estimated_cost_cny",
        "remaining_budget_cny",
        "ai_configured",
        "auto_enabled",
        "estimate_note",
        "warnings",
    ):
        assert key in payload

    # Cost must follow the service's _estimate_micros basis exactly (same prompt builder,
    # same max output tokens, current prices) for every pending paper.
    proposed = Topic(
        id=NEW_TOPIC_PLACEHOLDER_ID,
        slug="__preview__",
        name=name,
        description=description,
        include_keywords_json=["platform", "marketplace"],
        exclude_keywords_json=["call for papers"],
        push_threshold=80,
        is_active=True,
        relevance_hash="x",
        rule_version="y",
    )
    expected_micros = 0
    with runtime.session() as session:
        for pid in plan.pending_paper_ids:
            paper = session.get(Paper, pid)
            assert paper is not None
            expected_micros += estimate_quick_review_cost_micros(
                settings,
                title=paper.title,
                abstract=paper.abstract,
                journal_name=paper.journal.name,
                topics=[proposed],
            )
    assert plan.estimated_cost_micros == expected_micros
    assert expected_micros > 0

    # Preview is strictly read-only: no topic, match, job, cache or AI-call rows.
    counts = _counts(runtime)
    assert counts == {"topics": 0, "matches": 0, "quick_reads": 0, "relevance": 0, "jobs": 0, "deep_reads": 0}
    with runtime.session() as session:
        assert session.scalar(select(func.count(AICall.id))) == 0

    # Inactive new topic: keyword hits are still previewed, but nothing gets evaluated.
    inactive = plan_topic_impact(
        runtime,
        topic_id=None,
        name="平台运营（暂不启用）",
        description=description,
        include_keywords="platform",
        is_active=False,
    )
    assert inactive.matched == 2
    assert inactive.newly_pending == 0
    assert inactive.estimated_cost_micros == 0 and inactive.estimated_cost_cny == 0.0
    assert inactive.invalidated == 2  # rebuild_matches still runs on create
    assert inactive.warnings == ()

    # Exclusion and journal filters behave like evaluate_rules/rebuild_matches.
    excluded = plan_topic_impact(
        runtime,
        topic_id=None,
        name="排除测试",
        include_keywords="platform",
        exclude_keywords="competition",
        is_active=True,
    )
    assert excluded.matched == 1 and excluded.pending_paper_ids == (p1,)
    journal_filtered = plan_topic_impact(
        runtime,
        topic_id=None,
        name="仅 OPRE",
        include_keywords="platform",
        is_active=True,
        journal_codes=["opre"],
    )
    assert journal_filtered.matched == 0 and journal_filtered.newly_pending == 0

    # Unconfigured key: still estimates the hypothetical upper bound, but warns it is not spendable.
    settings.llm_api_key = ""
    no_key = plan_topic_impact(runtime, topic_id=None, name="平台运营", description=description, include_keywords="platform", is_active=True)
    assert no_key.ai_configured is False
    assert no_key.matched == 2 and no_key.newly_pending == 2
    assert no_key.estimated_cost_micros > 0
    assert any("尚未配置模型 API Key" in w for w in no_key.warnings)
    assert "不会产生费用" in no_key.estimate_note
    assert p3 not in no_key.pending_paper_ids


async def test_planning_respects_valid_cache_and_other_active_topics(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9011",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices and derive optimal mechanisms.",
    )
    _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9012",
        title="Platform Competition and Pricing",
        abstract="We model platform competition and pricing.",
    )
    p3 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9013",
        title="Supply Chain Risk and Inventory",
        abstract="We model supply chain risk and inventory decisions.",
    )

    topic_a = runtime.topics.create_topic(
        name="平台运营", description="平台定价与治理", include_keywords="platform", push_threshold=80
    )
    runtime.ai.llm = FakeLLM(_quick_answer)
    assert runtime.ai.enqueue_pending_quick_reviews(respect_auto=False)["enqueued"] == 2
    assert await _run_jobs(runtime, settings) == 2
    assert _counts(runtime)["quick_reads"] == 2

    # Unchanged edit: nothing is pending and nothing is invalidated.
    unchanged = plan_topic_impact(
        runtime,
        topic_id=topic_a.id,
        name=topic_a.name,
        description=topic_a.description,
        include_keywords=list(topic_a.include_keywords_json or []),
        exclude_keywords=list(topic_a.exclude_keywords_json or []),
        push_threshold=topic_a.push_threshold,
        is_active=True,
    )
    assert unchanged.matched == 2
    assert unchanged.newly_pending == 0
    assert unchanged.invalidated == 0
    assert unchanged.estimated_cost_micros == 0 and unchanged.estimated_cost_cny == 0.0

    # A new active topic matching only p3: valid caches for p1/p2 stay valid.
    plan_b = plan_topic_impact(
        runtime,
        topic_id=None,
        name="供应链",
        description="供应链风险与库存",
        include_keywords="supply chain",
        is_active=True,
    )
    assert plan_b.matched == 1
    assert plan_b.newly_pending == 1
    assert plan_b.pending_paper_ids == (p3,)
    assert plan_b.estimated_cost_micros > 0
    assert plan_b.invalidated == 1

    # Budget remaining reflects what has already been spent this month.
    usage = runtime.ai.usage_summary()
    assert usage.spent_micros > 0
    assert plan_b.remaining_budget_cny == pytest.approx(usage.remaining_cny, abs=1e-6)
    assert plan_b.remaining_budget_cny < 20.0
    assert plan_b.remaining_budget_micros == usage.remaining_micros

    # New inactive topic: keyword hit previewed, but no new evaluation is pending.
    inactive_b = plan_topic_impact(
        runtime,
        topic_id=None,
        name="供应链（停用）",
        description="供应链风险与库存",
        include_keywords="supply chain",
        is_active=False,
    )
    assert inactive_b.matched == 1 and inactive_b.newly_pending == 0


async def test_planning_edit_invalidation_semantics(runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9021",
        title="Platform Design with Strategic Sellers",
        abstract="We study platform pricing and marketplace design with strategic sellers.",
    )
    p2 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9022",
        title="Supply Chain Risk and Inventory",
        abstract="We model supply chain risk and inventory decisions.",
    )
    p3 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9023",
        title="Platform and Supply Chain Coordination",
        abstract="We study platform and supply chain coordination.",
    )
    topic = runtime.topics.create_topic(
        name="平台运营", description="平台定价与市场设计", include_keywords="platform", push_threshold=80
    )
    runtime.ai.llm = FakeLLM(_quick_answer)
    assert runtime.ai.enqueue_pending_quick_reviews(respect_auto=False)["enqueued"] == 2  # p1, p3
    assert await _run_jobs(runtime, settings) == 2
    assert _counts(runtime)["quick_reads"] == 2

    # ---- description (name/description hash) change: old | new invalidated --------------
    new_description = "只关注医疗运营与排队系统。"
    desc_plan = plan_topic_impact(
        runtime,
        topic_id=topic.id,
        name=topic.name,
        description=new_description,
        include_keywords=list(topic.include_keywords_json or []),
        exclude_keywords=[],
        push_threshold=80,
        is_active=True,
    )
    assert desc_plan.matched == 2  # keyword rules unchanged -> same candidate set
    assert desc_plan.newly_pending == 2  # both valid caches are invalidated by the description edit
    assert desc_plan.invalidated == 2
    assert set(desc_plan.pending_paper_ids) == {p1, p3}
    assert desc_plan.estimated_cost_micros > 0

    updated = runtime.topics.update_topic(topic.id, description=new_description)
    counts = _counts(runtime)
    assert counts["quick_reads"] == 0 and counts["relevance"] == 0
    real = runtime.ai.enqueue_pending_quick_reviews(respect_auto=False)
    assert real["enqueued"] == desc_plan.newly_pending == 2
    assert await _run_jobs(runtime, settings) == 2

    # ---- keyword-only change: old ^ new invalidated -------------------------------------
    add_plan = plan_topic_impact(
        runtime,
        topic_id=updated.id,
        name=updated.name,
        description=updated.description,
        include_keywords="platform\nsupply chain",
        exclude_keywords=[],
        push_threshold=80,
        is_active=True,
    )
    assert add_plan.matched == 3  # p1, p2, p3
    assert add_plan.invalidated == 1  # only p2 enters the match set (old ^ new)
    assert add_plan.newly_pending == 1
    assert add_plan.pending_paper_ids == (p2,)  # p1/p3 caches remain valid

    updated2 = runtime.topics.update_topic(topic.id, include_keywords="platform\nsupply chain")
    with runtime.session() as session:
        assert session.get(PaperQuickRead, p1) is not None
        assert session.get(PaperQuickRead, p3) is not None
        assert session.get(PaperQuickRead, p2) is None
    real2 = runtime.ai.enqueue_pending_quick_reviews(respect_auto=False)
    assert real2["enqueued"] == add_plan.newly_pending == 1
    assert await _run_jobs(runtime, settings) == 1
    assert _counts(runtime)["quick_reads"] == 3

    # ---- unrelated change (push threshold): nothing invalidated, nothing pending --------
    threshold_plan = plan_topic_impact(
        runtime,
        topic_id=updated2.id,
        name=updated2.name,
        description=updated2.description,
        include_keywords=list(updated2.include_keywords_json or []),
        exclude_keywords=[],
        push_threshold=60,
        is_active=True,
    )
    assert threshold_plan.matched == 3
    assert threshold_plan.invalidated == 0
    assert threshold_plan.newly_pending == 0
    assert threshold_plan.estimated_cost_micros == 0

    # ---- dropping a keyword: old ^ new = {p2}; p1/p3 caches survive, p2 not pending ------
    drop_plan = plan_topic_impact(
        runtime,
        topic_id=updated2.id,
        name=updated2.name,
        description=updated2.description,
        include_keywords="platform",
        exclude_keywords=[],
        push_threshold=80,
        is_active=True,
    )
    assert drop_plan.matched == 2
    assert drop_plan.invalidated == 1
    assert drop_plan.newly_pending == 0  # p2 leaves the match set and is not matched elsewhere
    updated3 = runtime.topics.update_topic(topic.id, include_keywords="platform")
    real3 = runtime.ai.enqueue_pending_quick_reviews(respect_auto=False)
    assert real3["enqueued"] == 0

    # ---- pausing / resuming only affects membership; no invalidation, no pending --------
    pause_plan = plan_topic_impact(
        runtime,
        topic_id=updated3.id,
        name=updated3.name,
        description=updated3.description,
        include_keywords=list(updated3.include_keywords_json or []),
        exclude_keywords=[],
        push_threshold=80,
        is_active=False,
    )
    assert pause_plan.matched == 2
    assert pause_plan.invalidated == 0
    assert pause_plan.newly_pending == 0  # only topic; inactive -> no active membership
    resume_plan = plan_topic_impact(
        runtime,
        topic_id=updated3.id,
        name=updated3.name,
        description=updated3.description,
        include_keywords=list(updated3.include_keywords_json or []),
        exclude_keywords=[],
        push_threshold=80,
        is_active=True,
    )
    assert resume_plan.newly_pending == 0  # caches are still valid under the same rules/description


# =========================================================================== F2: web routes
def test_topic_save_never_enqueues_without_explicit_evaluate(client, runtime):
    runtime.settings.llm_api_key = "sk-test"
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9101",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.",
    )
    p2 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9102",
        title="Supply Chain Risk and Inventory",
        abstract="We model supply chain risk and inventory decisions.",
    )
    base = {
        "name": "平台运营",
        "description": "关注平台/双边市场中的定价、准入、竞争与治理。",
        "include_keywords": "platform\nmarketplace",
        "exclude_keywords": "call for papers",
        "push_threshold": "80",
        "is_active": "true",
    }

    # 1) Create without evaluate -> saved only, even though AI is configured and a paper matches.
    resp = client.post("/topics", data=base, follow_redirects=False)
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert re.match(r"^/topics/\d+\?", loc)
    assert "notice=created" in loc and "evaluated" not in loc
    topic_id = int(re.search(r"/topics/(\d+)", loc).group(1))
    assert _jobs(runtime, "quick_review") == []
    with runtime.session() as session:
        matches = list(
            session.scalars(select(TopicPaperMatch).where(TopicPaperMatch.topic_id == topic_id)).all()
        )
        assert [m.paper_id for m in matches] == [p1]
    page = client.get(loc)
    assert page.status_code == 200
    assert "主题已创建（仅规则）" in page.text
    assert "本次未发起 AI 评估" in page.text
    assert _jobs(runtime, "quick_review") == []

    # 2) evaluate=0 / "false" is not truthy -> still no enqueue.
    other = {
        **base,
        "name": "供应链",
        "description": "供应链风险与库存。",
        "include_keywords": "supply chain",
        "exclude_keywords": "",
        "evaluate": "false",
    }
    resp_false = client.post("/topics", data=other, follow_redirects=False)
    assert resp_false.status_code == 303
    assert "evaluated" not in resp_false.headers["location"]
    other_id = int(re.search(r"/topics/(\d+)", resp_false.headers["location"]).group(1))
    assert _jobs(runtime, "quick_review") == []

    # 3) toggle (pause + resume) and rebuild only change state / keyword matches.
    assert client.post(f"/topics/{other_id}/toggle", follow_redirects=False).status_code == 303
    resumed = client.post(f"/topics/{other_id}/toggle", follow_redirects=False)
    assert resumed.status_code == 303 and "notice=resumed" in resumed.headers["location"]
    rebuilt_other = client.post(f"/topics/{other_id}/rebuild", follow_redirects=False)
    assert rebuilt_other.status_code == 303 and "notice=rebuilt" in rebuilt_other.headers["location"]
    assert _jobs(runtime, "quick_review") == []
    resumed_page = client.get(resumed.headers["location"])
    assert "主题已启用" in resumed_page.text and "本次未发起 AI 评估" in resumed_page.text
    rebuilt_page = client.get(rebuilt_other.headers["location"])
    assert "已重新初筛（仅关键词规则）" in rebuilt_page.text
    assert "不会自动发起 AI 评估" in rebuilt_page.text
    # Pause the second topic again so the next explicit evaluation only has P1 pending.
    paused_again = client.post(f"/topics/{other_id}/toggle", follow_redirects=False)
    assert paused_again.status_code == 303 and "notice=paused" in paused_again.headers["location"]
    assert _jobs(runtime, "quick_review") == []

    # 4) update without evaluate -> saved only, no enqueue.
    upd_no_eval = {**base, "description": "只关注平台治理与机制设计。"}
    r_update = client.post(f"/topics/{topic_id}", data=upd_no_eval, follow_redirects=False)
    assert r_update.status_code == 303
    assert "notice=saved" in r_update.headers["location"]
    assert "evaluated" not in r_update.headers["location"]
    assert _jobs(runtime, "quick_review") == []
    saved_page = client.get(r_update.headers["location"])
    assert "主题已保存（仅规则）" in saved_page.text
    assert "本次未发起 AI 评估" in saved_page.text

    # 5) explicit "保存并评估" (evaluate=1) enqueues all pending papers.
    upd_eval = {**base, "description": "只关注平台治理、机制设计与竞争。", "evaluate": "1"}
    r_eval = client.post(f"/topics/{topic_id}", data=upd_eval, follow_redirects=False)
    assert r_eval.status_code == 303
    loc_eval = r_eval.headers["location"]
    assert "notice=saved" in loc_eval and "evaluated=1" in loc_eval and "enqueued=1" in loc_eval
    quick_jobs = _jobs(runtime, "quick_review")
    assert len(quick_jobs) == 1
    assert quick_jobs[0].payload_json["paper_id"] == p1
    assert quick_jobs[0].status == "queued"
    page_eval = client.get(loc_eval)
    assert "主题已保存并已提交评估" in page_eval.text
    assert "本次新增入队 1 篇" in page_eval.text

    # rebuild after evaluate does not add jobs
    rebuilt = client.post(f"/topics/{topic_id}/rebuild", follow_redirects=False)
    assert rebuilt.status_code == 303 and "notice=rebuilt" in rebuilt.headers["location"]
    assert len(_jobs(runtime, "quick_review")) == 1

    # 6) explicit evaluate on create -> enqueues; P2 is new, P1's key already exists.
    create_eval = {
        **base,
        "name": "供应链与运营",
        "description": "供应链风险与库存。",
        "include_keywords": "supply chain",
        "exclude_keywords": "",
        "evaluate": "1",
    }
    r_create_eval = client.post("/topics", data=create_eval, follow_redirects=False)
    assert r_create_eval.status_code == 303
    loc_create_eval = r_create_eval.headers["location"]
    assert "notice=created" in loc_create_eval and "evaluated=1" in loc_create_eval
    assert "enqueued=1" in loc_create_eval
    jobs_after = _jobs(runtime, "quick_review")
    assert len(jobs_after) == 2
    assert {j.payload_json["paper_id"] for j in jobs_after} == {p1, p2}
    created_eval_page = client.get(loc_create_eval)
    assert "主题已创建并已提交评估" in created_eval_page.text

    # 7) AI unavailable (no key): evaluate=1 is ignored (save still succeeds, nothing enqueued).
    runtime.settings.llm_api_key = ""
    r_nokey = client.post(f"/topics/{topic_id}", data={**base, "description": "再次修改描述。", "evaluate": "1"}, follow_redirects=False)
    assert r_nokey.status_code == 303
    assert "evaluated" not in r_nokey.headers["location"]
    assert len(_jobs(runtime, "quick_review")) == 2


def test_topic_preview_json_and_full_page(client, runtime):
    runtime.settings.llm_api_key = "sk-test"
    _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9201",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.",
    )
    _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9202",
        title="Platform Competition and Pricing",
        abstract="We model platform competition and pricing decisions.",
    )
    base = {
        "name": "平台运营",
        "description": "关注平台定价与治理。",
        "include_keywords": "platform",
        "exclude_keywords": "",
        "push_threshold": "80",
        "is_active": "true",
        "journal_codes": [],
        "topic_id": "",
    }

    # ---- JSON preview (fetch headers) ----
    r = client.post("/topics/preview", data=base, headers=JSON_HEADERS)
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["matched"] == 2 and data["newly_pending"] == 2
    assert data["ai_configured"] is True and data["auto_enabled"] is True
    assert data["estimated_cost_micros"] > 0 and data["estimated_cost_cny"] > 0
    assert data["remaining_budget_cny"] == pytest.approx(20.0, abs=1e-6)
    assert data["topic_id"] is None and data["is_active"] is True
    assert isinstance(data["estimate_note"], str) and data["estimate_note"]
    assert data["warnings"] == []
    # Accept header alone is enough to get JSON.
    r_accept = client.post("/topics/preview", data=base, headers={"Accept": "application/json"})
    assert r_accept.status_code == 200 and r_accept.json()["matched"] == 2
    # Preview is read-only.
    assert _counts(runtime) == {"topics": 0, "matches": 0, "quick_reads": 0, "relevance": 0, "jobs": 0, "deep_reads": 0}

    # Journal filter + inactive flag flow through the same form fields.
    r_journal = client.post(
        "/topics/preview", data={**base, "journal_codes": ["opre"]}, headers=JSON_HEADERS
    )
    assert r_journal.status_code == 200
    d_journal = r_journal.json()
    assert d_journal["matched"] == 0 and d_journal["newly_pending"] == 0
    r_inactive = client.post(
        "/topics/preview",
        data={k: v for k, v in base.items() if k != "is_active"},
        headers=JSON_HEADERS,
    )
    assert r_inactive.status_code == 200
    d_inactive = r_inactive.json()
    assert d_inactive["is_active"] is False
    assert d_inactive["matched"] == 2 and d_inactive["newly_pending"] == 0
    assert d_inactive["estimated_cost_micros"] == 0

    # ---- fresh "new topic" page: placeholder preview, no paid action yet, no JS errors ----
    new_page = client.get("/topics/new")
    assert new_page.status_code == 200
    assert "保存前先看影响" in new_page.text and "仅保存规则" in new_page.text
    assert "data-tpf-eval-pack hidden>" in new_page.text
    assert "填好必填项并预览后" in new_page.text
    assert 'data-tpf-matched>—<' in new_page.text
    assert 'data-tpf-remaining>¥20.00<' in new_page.text
    # A no-JS "预览影响" submit on the new-topic page posts to /topics/preview and returns 200.
    new_preview = client.post("/topics/preview", data={**base, "topic_id": ""})
    assert new_preview.status_code == 200
    assert "data-tpf-eval-pack>" in new_preview.text

    # ---- JSON validation errors ----
    bad = client.post("/topics/preview", data={**base, "name": ""}, headers=JSON_HEADERS)
    assert bad.status_code == 422 and bad.json() == {"ok": False, "error": "主题名称不能为空"}
    bad_kw = client.post("/topics/preview", data={**base, "include_keywords": ""}, headers=JSON_HEADERS)
    assert bad_kw.status_code == 422 and bad_kw.json()["ok"] is False
    assert "包含关键词" in bad_kw.json()["error"]
    bad_topic = client.post("/topics/preview", data={**base, "topic_id": "99999"}, headers=JSON_HEADERS)
    assert bad_topic.status_code == 422 and bad_topic.json()["error"] == "主题不存在"

    # ---- non-JSON (no-JS "预览影响" button): full page with preserved inputs ----
    r_html = client.post("/topics/preview", data=base)
    assert r_html.status_code == 200
    html = r_html.text
    assert "保存前先看影响" in html
    assert "仅保存规则" in html
    assert "保存并评估（约 ¥" in html
    assert "将调用付费 AI，按预览费用估算" in html
    assert 'name="evaluate" value="1"' in html
    assert "data-tpf-eval-pack>" in html  # ready: not hidden
    assert '/static/topic_form.css' in html and '/static/topic_form.js' in html
    assert 'formaction="/topics/preview"' in html
    assert 'value="平台运营"' in html and ">platform</textarea>" in html
    assert "data-tpf-matched>2<" in html and "data-tpf-pending>2<" in html
    assert "data-tpf-cost>¥" in html and "data-tpf-remaining>¥20.00<" in html
    assert "本次未发起 AI 评估" not in html  # that's the detail notice, not the form
    # Note: submitting the preview form did not create anything or enqueue AI.
    assert _counts(runtime)["topics"] == 0 and _counts(runtime)["jobs"] == 0

    # ---- non-JSON invalid input: 422 page, inputs preserved, gentle error ----
    bad_html = client.post("/topics/preview", data={**base, "include_keywords": ""})
    assert bad_html.status_code == 422
    assert "无法预览" in bad_html.text
    assert "至少填写一个包含关键词" in bad_html.text
    assert "保存前仍会按规则初筛" in bad_html.text
    assert 'value="平台运营"' in bad_html.text

    # ---- edit page: initial preview is server-rendered ----
    topic = runtime.topics.create_topic(
        name="平台运营",
        description="关注平台定价与治理。",
        include_keywords="platform",
        exclude_keywords="",
        push_threshold=80,
    )
    edit = client.get(f"/topics/{topic.id}/edit")
    assert edit.status_code == 200
    assert "保存前先看影响" in edit.text
    assert "data-tpf-matched>2<" in edit.text
    assert f'name="topic_id" value="{topic.id}"' in edit.text
    assert "保存并评估（约 ¥" in edit.text
    edit_url = f"/topics/{topic.id}"
    assert f'action="{edit_url}"' in edit.text

    # Edit preview for changed keywords against the existing topic.
    edited = {**base, "include_keywords": "competition", "topic_id": str(topic.id)}
    r_edit = client.post("/topics/preview", data=edited, headers=JSON_HEADERS)
    assert r_edit.status_code == 200
    d_edit = r_edit.json()
    assert d_edit["ok"] is True and d_edit["topic_id"] == topic.id
    assert d_edit["matched"] == 1 and d_edit["newly_pending"] == 1
    r_edit_html = client.post("/topics/preview", data=edited)
    assert r_edit_html.status_code == 200
    assert f'action="{edit_url}"' in r_edit_html.text
    assert f'name="topic_id" value="{topic.id}"' in r_edit_html.text
    assert "data-tpf-matched>1<" in r_edit_html.text
    # Still only the one original topic; preview never writes.
    assert _counts(runtime)["topics"] == 1

    # ---- unconfigured key: no paid action is offered; warnings explain ----
    runtime.settings.llm_api_key = ""
    r_nokey = client.post("/topics/preview", data=base, headers=JSON_HEADERS)
    assert r_nokey.status_code == 200
    d_nokey = r_nokey.json()
    assert d_nokey["ai_configured"] is False
    assert any("尚未配置模型 API Key" in w for w in d_nokey["warnings"])
    assert "不会产生费用" in d_nokey["estimate_note"]
    html_nokey = client.post("/topics/preview", data=base).text
    assert "data-tpf-eval-pack hidden>" in html_nokey
    assert "只能“仅保存规则”" in html_nokey
    edit_nokey = client.get(f"/topics/{topic.id}/edit").text
    assert "data-tpf-eval-pack hidden>" in edit_nokey
    assert "只能“仅保存规则”" in edit_nokey


async def test_topic_detail_explicit_paid_evaluation_action(client, runtime):
    runtime.settings.llm_api_key = "sk-test"
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9301",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices and derive optimal mechanisms.",
    )
    _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9302",
        title="Supply Chain Risk and Inventory",
        abstract="We model supply chain risk and inventory decisions.",
    )
    topic = runtime.topics.create_topic(
        name="平台运营", description="平台定价与治理", include_keywords="platform", push_threshold=80
    )

    page = client.get(f"/topics/{topic.id}")
    assert page.status_code == 200
    text = page.text
    assert "评估待评论文（调用付费 AI）" in text
    assert 'action="/actions/ai-enqueue"' in text
    assert f'name="next_url" value="/topics/{topic.id}"' in text
    assert "预计待评估约 1 篇" in text
    assert "费用上限约 ¥" in text and "本月预算余额约 ¥20.00" in text
    assert "才会把所有启用主题下待评的命中论文加入 AI 队列" in text
    assert _jobs(runtime, "quick_review") == []

    # Explicit action from the topic page enqueues pending papers and returns to the topic.
    ok = client.post(
        "/actions/ai-enqueue", data={"next_url": f"/topics/{topic.id}"}, follow_redirects=False
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == f"/topics/{topic.id}?notice=evaluated&enqueued=1"
    jobs = _jobs(runtime, "quick_review")
    assert len(jobs) == 1 and jobs[0].payload_json["paper_id"] == p1
    landed = client.get(ok.headers["location"])
    assert landed.status_code == 200 and "已提交评估请求" in landed.text
    assert "本次新增入队 1 篇" in landed.text

    # After the worker finishes, nothing is pending: button disabled with explanation.
    runtime.ai.llm = FakeLLM(_quick_answer)
    assert await _run_jobs(runtime, runtime.settings) == 1
    page_cached = client.get(f"/topics/{topic.id}")
    assert "当前没有待评估的命中论文" in page_cached.text
    assert 'class="btn tpd-eval-btn" disabled aria-disabled="true"' in page_cached.text

    # Unconfigured key: disabled button + explicit reason; posting does nothing.
    runtime.settings.llm_api_key = ""
    page_nokey = client.get(f"/topics/{topic.id}")
    assert "尚未配置模型 API Key：无法发起评估" in page_nokey.text
    assert 'class="btn tpd-eval-btn" disabled aria-disabled="true"' in page_nokey.text
    assert "保存、重新初筛、启用/停用主题都只更新规则与命中状态，不会自动调用 AI" in page_nokey.text
    before = len(_jobs(runtime, "quick_review"))
    r = client.post("/actions/ai-enqueue", data={"next_url": f"/topics/{topic.id}"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/topics/{topic.id}?notice=eval_unavailable"
    assert len(_jobs(runtime, "quick_review")) == before
    unavailable_page = client.get(r.headers["location"])
    assert "未能发起评估" in unavailable_page.text
    assert "本次没有调用 AI" in unavailable_page.text

    # Unsafe / external next_url values fall back to /usage (never redirect off-site).
    for bad_next in ("https://evil.example/x", "//evil.example/x", "javascript:alert(1)"):
        bad = client.post("/actions/ai-enqueue", data={"next_url": bad_next}, follow_redirects=False)
        assert bad.status_code == 303 and bad.headers["location"] == "/usage"
    assert len(_jobs(runtime, "quick_review")) == before

    # The /usage page form (no next_url) still lands on /usage.
    r_default = client.post("/actions/ai-enqueue", follow_redirects=False)
    assert r_default.status_code == 303 and r_default.headers["location"] == "/usage"


# =========================================================================== F4: deep read
async def test_deep_read_json_post_status_queued_running_done(client, runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9401",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices with strategic sellers and derive optimal mechanisms.",
    )
    fake = FakeLLM(_deep_answer(), prompt_tokens=200, completion_tokens=100)
    runtime.ai.llm = fake

    # idle before anything is requested
    s0 = client.get(f"/papers/{p1}/deep-read/status")
    assert s0.status_code == 200
    d0 = s0.json()
    assert d0["ok"] is True and d0["state"] == "idle" and d0["job_id"] is None
    assert d0["attempts"] == 0 and d0["max_attempts"] == 0
    assert d0["error"] is None and d0["last_error"] is None
    assert "html" not in d0
    assert d0["configured"] is True

    # POST JSON -> queued job
    r1 = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True and d1["state"] == "queued" and d1["created"] is True
    assert isinstance(d1["job_id"], int) and d1["message"]
    assert "html" not in d1
    job_id = d1["job_id"]
    job = runtime.queue.get(job_id)
    assert job is not None and job.type == "deep_read" and job.status == "queued"
    with runtime.session() as session:
        paper_row = get_paper(session, p1)
        assert paper_row is not None
        expected_hash = runtime.ai.deep_input_hash(paper_row)
    assert job.idempotency_key == f"deep:{p1}:{expected_hash[:16]}"
    assert job.payload_json["paper_id"] == p1 and job.payload_json["input_hash"]
    assert job.max_attempts == 2 and job.priority == 50

    s1 = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s1["state"] == "queued" and s1["job_id"] == job_id
    assert s1["attempts"] == 0 and s1["error"] is None and s1["last_error"] is None

    # idempotent while queued: same job, created False, no extra row
    r2 = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS).json()
    assert r2["state"] == "queued" and r2["created"] is False and r2["job_id"] == job_id
    assert [j.id for j in _jobs(runtime, "deep_read")] == [job_id]

    # running state (as the worker would set it)
    with runtime.session() as session:
        row = session.get(Job, job_id)
        row.status = "running"
        row.attempts = 1
        session.commit()
    s2 = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s2["state"] == "running" and s2["job_id"] == job_id and s2["attempts"] == 1
    assert s2["error"] is None and "html" not in s2
    r3 = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS).json()
    assert r3["state"] == "running" and r3["created"] is False and r3["job_id"] == job_id

    # reset to queued (as if the worker had not claimed it yet) and let the Worker finish it
    with runtime.session() as session:
        row = session.get(Job, job_id)
        row.status = "queued"
        row.attempts = 0
        session.commit()
    assert await _run_jobs(runtime, settings) == 1
    assert len(fake.calls) == 1

    # done: status carries the server-rendered _deep_read_result.html fragment
    s3 = client.get(f"/papers/{p1}/deep-read/status")
    assert s3.status_code == 200
    d3 = s3.json()
    assert d3["ok"] is True and d3["state"] == "done" and d3["job_id"] == job_id
    assert d3["error"] is None and d3["attempts"] == 1
    html = d3["html"]
    assert 'data-deep-result' in html and "deep-result-badge" in html
    assert "研究平台设计问题。" in html and "derive optimal mechanisms" in html
    assert "基于摘要 · 非全文精读" in html
    assert "<html" not in html.lower() and "<!doctype" not in html.lower()
    with runtime.session() as session:
        assert session.get(PaperDeepRead, (p1, DEEP_TEMPLATE)) is not None

    # cached: POST returns done + html and does not create a job or call the model again
    r4 = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS)
    assert r4.status_code == 200
    d4 = r4.json()
    assert d4["ok"] is True and d4["state"] == "done" and d4["created"] is False
    assert d4["job_id"] == job_id and "研究平台设计问题。" in d4["html"]
    assert len(_jobs(runtime, "deep_read")) == 1 and len(fake.calls) == 1

    # non-JSON POST with a valid cache -> 303 ?deep=done, still no new job / LLM call
    r4_form = client.post(f"/papers/{p1}/deep-read", follow_redirects=False)
    assert r4_form.status_code == 303 and r4_form.headers["location"] == f"/papers/{p1}?deep=done"
    assert len(_jobs(runtime, "deep_read")) == 1 and len(fake.calls) == 1

    # page context helper: done + cache
    ctx = _deep_ctx(runtime, p1)
    assert ctx["deep_state"] == "done" and ctx["deep_read"] is not None
    assert ctx["deep_has_cache"] is True and ctx["deep_error"] == "" and ctx["deep_job_id"] == job_id
    page = client.get(f"/papers/{p1}")
    assert page.status_code == 200
    assert 'data-state="done"' in page.text and 'data-has-result="true"' in page.text
    assert "data-deep-result" in page.text

    # a valid cache is still served even if the key has since been removed
    settings.llm_api_key = ""
    still_done = client.get(f"/papers/{p1}/deep-read/status").json()
    assert still_done["state"] == "done" and "html" in still_done
    nokey_post = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS)
    assert nokey_post.status_code == 409 and nokey_post.json()["error"] == "nokey"
    assert len(_jobs(runtime, "deep_read")) == 1


def test_deep_read_nokey_missing_paper_and_redirect_fallback(client, runtime):
    settings = runtime.settings
    settings.llm_api_key = ""
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9501",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices and derive optimal mechanisms.",
    )

    # no key -> JSON 409 nokey, no job
    r = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS)
    assert r.status_code == 409
    d = r.json()
    assert d["ok"] is False and d["error"] == "nokey" and "API Key" in d["message"]
    assert _jobs(runtime, "deep_read") == []

    # no key -> non-JSON 303 to ?deep=nokey
    r2 = client.post(f"/papers/{p1}/deep-read", follow_redirects=False)
    assert r2.status_code == 303 and r2.headers["location"] == f"/papers/{p1}?deep=nokey"
    page_nokey = client.get(r2.headers["location"])
    assert page_nokey.status_code == 200
    assert 'data-state="idle"' in page_nokey.text
    assert 'data-legacy-status="nokey"' in page_nokey.text
    assert "尚未配置模型 API Key" in page_nokey.text

    # missing paper -> 404 JSON / 404 page
    s = client.get("/papers/999999/deep-read/status")
    assert s.status_code == 404
    assert s.json()["ok"] is False and s.json()["error"] == "paper_not_found"
    pm = client.post("/papers/999999/deep-read", headers=JSON_HEADERS)
    assert pm.status_code == 404 and pm.json()["error"] == "paper_not_found"
    pm2 = client.post("/papers/999999/deep-read", follow_redirects=False)
    assert pm2.status_code == 404

    # with key: non-JSON POST -> 303 ?deep=queued; page renders queued state before any cache exists
    settings.llm_api_key = "sk-test"
    r3 = client.post(f"/papers/{p1}/deep-read", follow_redirects=False)
    assert r3.status_code == 303 and r3.headers["location"] == f"/papers/{p1}?deep=queued"
    assert len(_jobs(runtime, "deep_read")) == 1
    ctx = _deep_ctx(runtime, p1)
    assert ctx["deep_read"] is None and ctx["deep_state"] == "queued"
    assert ctx["deep_error"] == "" and ctx["deep_has_cache"] is False
    assert isinstance(ctx["deep_job_id"], int)
    page = client.get(f"/papers/{p1}?deep=queued")
    assert page.status_code == 200
    assert 'data-state="queued"' in page.text
    assert 'data-legacy-status="queued"' in page.text
    assert 'data-has-result="false"' in page.text

    # non-JSON POST again while queued -> redirects to ?deep=queued, no duplicate job
    r4 = client.post(f"/papers/{p1}/deep-read", follow_redirects=False)
    assert r4.status_code == 303 and r4.headers["location"] == f"/papers/{p1}?deep=queued"
    assert len(_jobs(runtime, "deep_read")) == 1


async def test_deep_read_failed_job_is_retryable_with_new_key(client, runtime):
    settings = runtime.settings
    settings.llm_api_key = "sk-test"
    p1 = _insert_paper(
        runtime,
        doi="10.1287/mnsc.2099.9601",
        title="Platform Design with Strategic Sellers",
        abstract="We study a platform's design choices and derive optimal mechanisms.",
    )

    # Attempt 1: retryable failure -> the same job is re-queued with last_error (auto-retry window).
    runtime.ai.llm = FakeLLM(error=LLMError("upstream timeout", code="timeout", retryable=True))
    first = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS).json()
    assert first["ok"] is True and first["state"] == "queued" and first["created"] is True
    first_id = first["job_id"]
    assert await _run_jobs(runtime, settings) == 1
    job1 = runtime.queue.get(first_id)
    assert job1 is not None and job1.status == "queued" and job1.attempts == 1 and job1.last_error

    s_retry = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s_retry["state"] == "queued" and s_retry["job_id"] == first_id
    assert s_retry["error"] is None  # not a terminal failure
    assert s_retry["attempts"] == 1 and s_retry["max_attempts"] == 2
    assert isinstance(s_retry["last_error"], str) and "timeout" in s_retry["last_error"]
    assert "html" not in s_retry

    # While the retry is already queued, POST reuses it instead of piling up jobs.
    reuse = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS).json()
    assert reuse["state"] == "queued" and reuse["created"] is False and reuse["job_id"] == first_id
    assert [j.id for j in _jobs(runtime, "deep_read")] == [first_id]

    # Attempt 2: permanent failure -> failed with a readable, bounded error.
    runtime.ai.llm = FakeLLM(error=LLMError("invalid api key", code="auth", retryable=False))
    with runtime.session() as session:
        row = session.get(Job, first_id)
        row.available_at = utcnow()
        session.commit()
    assert await _run_jobs(runtime, settings) == 1
    job1 = runtime.queue.get(first_id)
    assert job1 is not None and job1.status == "failed" and job1.attempts == 2
    assert job1.last_error and "invalid api key" in job1.last_error

    s_failed = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s_failed["state"] == "failed" and s_failed["job_id"] == first_id
    assert s_failed["attempts"] == 2 and s_failed["max_attempts"] == 2
    assert s_failed["error"] and "invalid api key" in s_failed["error"]
    assert len(s_failed["error"]) <= 200
    assert s_failed["last_error"] == s_failed["error"]
    assert "html" not in s_failed
    assert "PermanentJobError" not in s_failed["error"]  # class prefix stripped for readability

    ctx = _deep_ctx(runtime, p1)
    assert ctx["deep_state"] == "failed" and ctx["deep_read"] is None
    assert ctx["deep_error"] and "invalid api key" in ctx["deep_error"]
    assert ctx["deep_has_cache"] is False and ctx["deep_job_id"] == first_id
    page_failed = client.get(f"/papers/{p1}")
    assert page_failed.status_code == 200
    assert 'data-state="failed"' in page_failed.text
    # the readable error is rendered, never the raw exception class prefix
    assert "invalid api key" in page_failed.text

    # Retry: a brand-new job with a fresh ":retry:" key is created (the failed job is not reused).
    runtime.ai.llm = FakeLLM(_deep_answer(), prompt_tokens=200, completion_tokens=100)
    retry_resp = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS)
    assert retry_resp.status_code == 200
    rd = retry_resp.json()
    assert rd["ok"] is True and rd["state"] == "queued" and rd["created"] is True
    second_id = rd["job_id"]
    assert second_id > first_id
    jobs = _jobs(runtime, "deep_read")
    assert [j.id for j in jobs] == [first_id, second_id]
    retry_job = jobs[-1]
    assert retry_job.status == "queued" and retry_job.payload_json["paper_id"] == p1
    assert retry_job.idempotency_key.startswith(f"deep:{p1}:") and ":retry:" in retry_job.idempotency_key
    assert retry_job.priority == 50 and retry_job.max_attempts == 2
    assert retry_job.payload_json["input_hash"] == jobs[0].payload_json["input_hash"]

    s_second = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s_second["state"] == "queued" and s_second["job_id"] == second_id and s_second["error"] is None

    # The retry succeeds -> done with html.
    assert await _run_jobs(runtime, settings) == 1
    s_done = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s_done["state"] == "done" and s_done["job_id"] == second_id
    assert "研究平台设计问题。" in s_done["html"]

    # Succeeded job but no current cache (e.g. cache row removed/mismatched): state is idle,
    # and POST creates yet another fresh retry job instead of reusing the succeeded one.
    with runtime.session() as session:
        row = session.get(PaperDeepRead, (p1, DEEP_TEMPLATE))
        assert row is not None
        session.delete(row)
        session.commit()
    s_stale = client.get(f"/papers/{p1}/deep-read/status").json()
    assert s_stale["state"] == "idle" and s_stale["job_id"] == second_id and "html" not in s_stale
    assert s_stale["error"] is None and s_stale["last_error"] is None
    third = client.post(f"/papers/{p1}/deep-read", headers=JSON_HEADERS).json()
    assert third["ok"] is True and third["state"] == "queued" and third["created"] is True
    assert third["job_id"] > second_id
    jobs3 = _jobs(runtime, "deep_read")
    assert len(jobs3) == 3 and ":retry:" in jobs3[-1].idempotency_key
    assert third["message"] and "队列" in third["message"]
