"""Read-only impact preview for a proposed topic change.

The helpers in this module are deliberately side-effect free: they never write to
the database and never call an LLM.  They answer three questions before a user
saves a topic:

* how many research papers the proposed keyword rules would match (``matched``);
* how many papers would be pending an AI quick review after the save
  (``newly_pending``) -- i.e. what "保存并评估" would enqueue right now;
* what the worst-case cost of those quick reviews is at the current prices
  (``estimated_cost_cny``), together with the remaining monthly budget.

The invalidation logic mirrors :meth:`app.topics.service.TopicService.update_topic`
and :meth:`TopicService.rebuild_matches`:

* creating a topic always invalidates the new matches (``force_invalidate=True``);
* changing the name/description invalidates ``old | new`` matches;
* changing only the keyword rules invalidates ``old ^ new`` matches;
* unrelated edits (threshold / journals / active flag) invalidate nothing.

Invalidating a paper deletes its ``PaperQuickRead`` row and all of its
``TopicRelevance`` rows.  Everything else follows the exact same cache-checking
rules as :meth:`app.ai.service.AIService.enqueue_pending_quick_reviews`, so the
preview and the real enqueue agree on which papers are pending.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.ai.models import PaperQuickRead
from app.ai.prompts import QUICK_SYSTEM_PROMPT, build_quick_user_prompt
from app.ai.service import MICROS_PER_CNY, AIService, _estimate_micros
from app.catalog.models import Journal
from app.papers.models import Paper
from app.topics.models import Topic, TopicPaperMatch, TopicRelevance
from app.topics.rules import evaluate_rules, parse_keywords, relevance_hash, rule_hash
from app.topics.service import TopicValidationError

#: Placeholder id used for a not-yet-created topic when hashing/costing the prompt.
#: A brand-new topic can never match an existing cached quick read, and a large
#: placeholder keeps the prompt-length estimate on the conservative (upper) side.
NEW_TOPIC_PLACEHOLDER_ID = 999_999

ESTIMATE_NOTE_BASE = (
    "预计待评估 = 保存后命中任一启用主题、且没有当前有效速判缓存的论文数"
    "（含因本次描述/关键词变化而失效的旧缓存）。保存规则本身不会调用 AI。"
)


@dataclass(frozen=True)
class TopicImpactPlan:
    """Result of :func:`plan_topic_impact`; safe to serialise as JSON."""

    topic_id: int | None
    is_active: bool
    matched: int
    newly_pending: int
    invalidated: int
    matched_paper_ids: tuple[int, ...] = field(default_factory=tuple)
    pending_paper_ids: tuple[int, ...] = field(default_factory=tuple)
    estimated_cost_micros: int = 0
    estimated_cost_cny: float = 0.0
    remaining_budget_cny: float = 0.0
    remaining_budget_micros: int = 0
    ai_configured: bool = False
    auto_enabled: bool = False
    estimate_note: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "topic_id": self.topic_id,
            "is_active": self.is_active,
            "matched": self.matched,
            "newly_pending": self.newly_pending,
            "invalidated": self.invalidated,
            "estimated_cost_micros": self.estimated_cost_micros,
            "estimated_cost_cny": self.estimated_cost_cny,
            "remaining_budget_cny": self.remaining_budget_cny,
            "remaining_budget_micros": self.remaining_budget_micros,
            "ai_configured": self.ai_configured,
            "auto_enabled": self.auto_enabled,
            "estimate_note": self.estimate_note,
            "warnings": list(self.warnings),
        }


def estimate_quick_review_cost_micros(
    settings: Any,
    *,
    title: str,
    abstract: str | None,
    journal_name: str,
    topics: Sequence[Any],
) -> int:
    """Upper-bound cost (in micros) of one quick review, same basis as the service.

    Mirrors ``AIService.review_paper_quick``: the prompt contains the quick system
    prompt plus ``build_quick_user_prompt`` with every matched active topic, and
    the full ``llm_quick_max_tokens`` output allowance is priced in.
    """

    cards = [
        {"id": int(t.id), "name": t.name, "description": t.description}
        for t in sorted(topics, key=lambda item: int(item.id))
    ]
    user_prompt = build_quick_user_prompt(
        title=title,
        abstract=abstract,
        journal_name=journal_name,
        topics=cards,
    )
    input_chars = len(QUICK_SYSTEM_PROMPT) + len(user_prompt)
    return _estimate_micros(input_chars, settings.llm_quick_max_tokens, settings)


def _quick_input_hash(rt: Any, paper: Paper, topics: list[Topic]) -> str:
    """Use the live AIService hash when available, else the same pure computation."""

    ai = getattr(rt, "ai", None)
    if ai is not None and hasattr(ai, "quick_input_hash"):
        return ai.quick_input_hash(paper, topics)
    # AIService.quick_input_hash only reads ``self.settings.llm_model``; a tiny stub
    # keeps the preview usable even when the AI service object is absent.
    stub = SimpleNamespace(settings=rt.settings)
    return AIService.quick_input_hash(stub, paper, topics)  # type: ignore[arg-type]


def _ceil_cny(micros: int) -> float:
    """Round a micros amount *up* to 4 decimal places of CNY (never understate)."""

    if micros <= 0:
        return 0.0
    return round(math.ceil(micros / 100.0) * 100 / MICROS_PER_CNY, 4)


def plan_topic_impact(
    rt: Any,
    *,
    topic_id: int | None,
    name: str,
    description: str = "",
    include_keywords: str | list[str] | None = None,
    exclude_keywords: str | list[str] | None = None,
    push_threshold: int = 80,
    is_active: bool = True,
    journal_codes: list[str] | None = None,
) -> TopicImpactPlan:
    """Compute the read-only impact preview for creating/updating a topic.

    Raises :class:`TopicValidationError` when the proposed topic would be rejected
    by :class:`app.topics.service.TopicService` (empty name, no include keywords,
    unknown journal code, unknown topic id, ...).
    """

    settings = rt.settings
    clean_name = (name or "").strip()
    if not clean_name:
        raise TopicValidationError("主题名称不能为空")
    if len(clean_name) > 120:
        raise TopicValidationError("主题名称最多 120 个字符")
    includes = parse_keywords(include_keywords)
    excludes = parse_keywords(exclude_keywords)
    if not includes:
        raise TopicValidationError("至少填写一个包含关键词（用于规则初筛）")
    try:
        threshold = max(0, min(100, int(push_threshold)))
    except (TypeError, ValueError) as exc:
        raise TopicValidationError("推送阈值需为 0–100 的整数") from exc
    active = bool(is_active)
    clean_description = (description or "").strip()
    codes = [c.strip() for c in (journal_codes or []) if c and c.strip()]

    new_rel_hash = relevance_hash(clean_name, clean_description)
    new_rule_hash = rule_hash(includes, excludes)
    ai_configured = bool(rt.ai is not None and rt.ai.configured)

    with rt.session() as session:
        journals = list(session.scalars(select(Journal)).all())
        code_to_id = {j.code: j.id for j in journals}
        unknown_codes = sorted(set(codes) - set(code_to_id))
        if unknown_codes:
            raise TopicValidationError(f"未知期刊代码：{', '.join(unknown_codes)}")
        allowed_journal_ids = {code_to_id[c] for c in codes}

        existing_topic: Topic | None = None
        if topic_id is not None:
            existing_topic = session.get(Topic, topic_id)
            if existing_topic is None:
                raise TopicValidationError("主题不存在")

        # ---- existing state (all read-only selects) --------------------------------
        papers = list(
            session.scalars(
                select(Paper)
                .options(selectinload(Paper.journal))
                .where(Paper.is_research.is_(True))
                .order_by(Paper.id)
            ).all()
        )
        paper_by_id = {paper.id: paper for paper in papers}

        existing_topics = list(session.scalars(select(Topic).order_by(Topic.id)).all())
        stored_matches: dict[int, set[int]] = {}
        for tid, pid in session.execute(
            select(TopicPaperMatch.topic_id, TopicPaperMatch.paper_id)
        ).all():
            stored_matches.setdefault(int(tid), set()).add(int(pid))

        quick_hash_by_paper: dict[int, str] = {
            int(pid): str(input_hash)
            for pid, input_hash in session.execute(
                select(PaperQuickRead.paper_id, PaperQuickRead.input_hash)
            ).all()
        }
        relevance_by_paper: dict[int, list[tuple[int, str]]] = {}
        for pid, tid, input_hash in session.execute(
            select(TopicRelevance.paper_id, TopicRelevance.topic_id, TopicRelevance.input_hash)
        ).all():
            relevance_by_paper.setdefault(int(pid), []).append((int(tid), str(input_hash)))

        # ---- proposed match set (same rule engine as rebuild_matches) --------------
        new_ids: set[int] = set()
        for paper in papers:
            if allowed_journal_ids and paper.journal_id not in allowed_journal_ids:
                continue
            result = evaluate_rules(
                title=paper.title,
                abstract=paper.abstract,
                include_keywords=includes,
                exclude_keywords=excludes,
            )
            if result.passed:
                new_ids.add(paper.id)

        # A transient Topic carrying the *proposed* final values.  It is never added
        # to the session; it only feeds quick_input_hash / prompt building.
        proposed_id = topic_id if topic_id is not None else NEW_TOPIC_PLACEHOLDER_ID
        proposed_topic = Topic(
            id=proposed_id,
            slug="__impact_preview__",
            name=clean_name,
            description=clean_description,
            include_keywords_json=includes,
            exclude_keywords_json=excludes,
            push_threshold=threshold,
            is_active=active,
            relevance_hash=new_rel_hash,
            rule_version=new_rule_hash,
        )

        # ---- which papers would have their cached AI results invalidated? ----------
        if existing_topic is None:
            # create_topic -> rebuild_matches(force_invalidate=True)
            old_ids: set[int] = set()
            affected: set[int] = set(new_ids)
        else:
            old_ids = set(stored_matches.get(int(existing_topic.id), set()))
            relevance_changed = new_rel_hash != (existing_topic.relevance_hash or "")
            rules_changed = new_rule_hash != (existing_topic.rule_version or "")
            if relevance_changed:
                affected = old_ids | new_ids
            elif rules_changed:
                affected = old_ids ^ new_ids
            else:
                affected = set()

        # ---- final active membership after the save --------------------------------
        # Other topics are not rebuilt when this one is saved, so their stored matches
        # are exactly what enqueue_pending_quick_reviews will see.
        final_topics_by_paper: dict[int, list[Topic]] = {}
        for other in existing_topics:
            if topic_id is not None and other.id == topic_id:
                continue
            if not other.is_active:
                continue
            for pid in stored_matches.get(int(other.id), set()):
                if pid in paper_by_id:
                    final_topics_by_paper.setdefault(pid, []).append(other)
        if active:
            for pid in new_ids:
                final_topics_by_paper.setdefault(pid, []).append(proposed_topic)

        # ---- pending + cost --------------------------------------------------------
        pending_ids: list[int] = []
        cost_micros = 0
        for pid in sorted(final_topics_by_paper):
            paper = paper_by_id[pid]
            topics_for_paper = sorted(final_topics_by_paper[pid], key=lambda t: int(t.id))
            final_hash = _quick_input_hash(rt, paper, topics_for_paper)

            if pid not in affected:
                cached_hash = quick_hash_by_paper.get(pid)
                if cached_hash == final_hash:
                    topic_ids = {int(t.id) for t in topics_for_paper}
                    cached_rows = sum(
                        1
                        for tid, input_hash in relevance_by_paper.get(pid, ())
                        if input_hash == final_hash and tid in topic_ids
                    )
                    if cached_rows == len(topics_for_paper):
                        continue
                # If the cache existed but this save invalidates it, it is stale too.
            pending_ids.append(pid)
            journal_name = paper.journal.name if paper.journal else ""
            cost_micros += estimate_quick_review_cost_micros(
                settings,
                title=paper.title,
                abstract=paper.abstract,
                journal_name=journal_name,
                topics=topics_for_paper,
            )

        # ---- budget ----------------------------------------------------------------
        if rt.ai is not None:
            usage = rt.ai.usage_summary()
            remaining_micros = int(usage.remaining_micros)
            remaining_cny = round(remaining_micros / MICROS_PER_CNY, 4)
        else:
            remaining_cny = round(float(settings.llm_monthly_budget_cny), 4)
            remaining_micros = int(round(remaining_cny * MICROS_PER_CNY))

        matched_count = len(new_ids)
        pending_count = len(pending_ids)
        cost_cny = _ceil_cny(cost_micros)

        # ---- human-readable explanation --------------------------------------------
        input_price = settings.llm_input_price_per_million_cny
        output_price = settings.llm_output_price_per_million_cny
        max_tokens = settings.llm_quick_max_tokens
        note_parts = [ESTIMATE_NOTE_BASE]
        if pending_count > 0:
            note_parts.append(
                f"费用上限按当前单价（输入 ¥{input_price:g}/百万 tokens、输出 ¥{output_price:g}/百万 tokens）"
                f"与每次速判最多 {max_tokens} 输出 tokens 估算：输入按字符数保守折算为 tokens，"
                "并把该论文命中的全部启用主题拼入 prompt；实际扣费以模型服务商账单为准。"
            )
        else:
            note_parts.append("保存后没有需要新评估的论文，本次不会产生新的 AI 费用。")
        if not ai_configured:
            note_parts.append("尚未配置模型 API Key：保存只做规则初筛，不会产生费用；费用数字仅为配置 Key 后的上限参考。")
        elif not active:
            note_parts.append("主题处于停用状态：保存后不参与 AI 评估；只有点击“保存并评估”或稍后启用并显式评估才会调用付费 AI。")

        warnings: list[str] = []
        if not ai_configured:
            warnings.append("尚未配置模型 API Key：只能保存规则初筛，不会产生 AI 费用。")
        if pending_count > 0 and cost_micros > remaining_micros:
            warnings.append(
                f"按上限估算的费用（¥{cost_cny:.4f}）超过本月预算余额（¥{remaining_cny:.2f}），"
                "超出的论文会被预算保护延期到下次预算周期。"
            )
        if not active and pending_count > 0:
            warnings.append(
                f"主题处于停用状态：本主题的 {matched_count} 篇命中不会进入评估，"
                f"但描述/关键词变化会使旧缓存失效，仍有 {pending_count} 篇待评估。"
            )

        return TopicImpactPlan(
            topic_id=topic_id,
            is_active=active,
            matched=matched_count,
            newly_pending=pending_count,
            invalidated=len(affected),
            matched_paper_ids=tuple(sorted(new_ids)),
            pending_paper_ids=tuple(pending_ids),
            estimated_cost_micros=cost_micros,
            estimated_cost_cny=cost_cny,
            remaining_budget_cny=remaining_cny,
            remaining_budget_micros=remaining_micros,
            ai_configured=ai_configured,
            auto_enabled=bool(settings.ai_auto_enabled),
            estimate_note="".join(note_parts),
            warnings=tuple(warnings),
        )
