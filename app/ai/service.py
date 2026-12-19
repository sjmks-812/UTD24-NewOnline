from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.deepseek import DeepSeekClient, LLMResult
from app.ai.errors import (
    AIConfigError,
    AIResponseError,
    BudgetExceeded,
    LLMError,
)
from app.ai.models import AICall, PaperDeepRead, PaperQuickRead
from app.ai.prompts import (
    DEEP_PROMPT_VERSION,
    DEEP_SYSTEM_PROMPT,
    DEEP_TEMPLATE_CODE,
    QUICK_PROMPT_VERSION,
    QUICK_SYSTEM_PROMPT,
    build_deep_user_prompt,
    build_quick_user_prompt,
)
from app.ai.schemas import (
    DeepReadPayload,
    QuickReviewPayload,
    parse_json_content,
    score_label,
)
from app.core.config import Settings
from app.core.timeutil import utcnow
from app.jobs.errors import PermanentJobError
from app.jobs.queue import JobQueue
from app.papers.models import Paper
from app.topics.models import Topic, TopicPaperMatch, TopicRelevance

logger = logging.getLogger(__name__)

MICROS_PER_CNY = 1_000_000


@dataclass(frozen=True)
class UsageSummary:
    month_start: datetime
    month_end: datetime
    budget_micros: int
    spent_micros: int
    reserved_micros: int
    calls_succeeded: int
    calls_failed: int
    calls_reserved: int
    prompt_tokens: int
    completion_tokens: int

    @property
    def spent_cny(self) -> float:
        return round(self.spent_micros / MICROS_PER_CNY, 4)

    @property
    def reserved_cny(self) -> float:
        return round(self.reserved_micros / MICROS_PER_CNY, 4)

    @property
    def budget_cny(self) -> float:
        return round(self.budget_micros / MICROS_PER_CNY, 4)

    @property
    def remaining_micros(self) -> int:
        return max(0, self.budget_micros - self.spent_micros - self.reserved_micros)

    @property
    def remaining_cny(self) -> float:
        return round(self.remaining_micros / MICROS_PER_CNY, 4)

    def as_dict(self) -> dict[str, Any]:
        return {
            "month_start": self.month_start.isoformat(),
            "month_end": self.month_end.isoformat(),
            "budget_cny": self.budget_cny,
            "spent_cny": self.spent_cny,
            "reserved_cny": self.reserved_cny,
            "remaining_cny": self.remaining_cny,
            "budget_micros": self.budget_micros,
            "spent_micros": self.spent_micros,
            "reserved_micros": self.reserved_micros,
            "calls_succeeded": self.calls_succeeded,
            "calls_failed": self.calls_failed,
            "calls_reserved": self.calls_reserved,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


def month_bounds(tz_name: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return [month_start, next_month_start) as UTC-aware datetimes in the user's tz."""
    tz = ZoneInfo(tz_name)
    local_now = now.astimezone(tz) if now else datetime.now(tz)
    start_local = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start_local.month == 12:
        end_local = start_local.replace(year=start_local.year + 1, month=1)
    else:
        end_local = start_local.replace(month=start_local.month + 1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _micros_from_tokens(prompt_tokens: int, completion_tokens: int, settings: Settings) -> int:
    value = (
        Decimal(prompt_tokens) * Decimal(str(settings.llm_input_price_per_million_cny))
        + Decimal(completion_tokens) * Decimal(str(settings.llm_output_price_per_million_cny))
    )
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def _estimate_micros(input_chars: int, max_output_tokens: int, settings: Settings) -> int:
    # Conservative: one input token per character (real tokenization is usually fewer),
    # plus the full max_tokens output allowance.
    value = (
        Decimal(max(1, input_chars)) * Decimal(str(settings.llm_input_price_per_million_cny))
        + Decimal(max_output_tokens) * Decimal(str(settings.llm_output_price_per_million_cny))
    )
    return int(math.ceil(value))


def _cny_to_micros(amount: float) -> int:
    return int(
        (Decimal(str(amount)) * MICROS_PER_CNY).to_integral_value(rounding=ROUND_HALF_UP)
    )


class AIService:
    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        queue: JobQueue | None = None,
        llm: DeepSeekClient | Any | None = None,
    ):
        self.settings = settings
        self.session_factory = session_factory
        self.queue = queue
        self.llm = llm or DeepSeekClient(settings)

    @property
    def configured(self) -> bool:
        return bool(self.settings.llm_api_key.strip())

    # ------------------------------------------------------------- budget ledger
    def usage_summary(self, now: datetime | None = None) -> UsageSummary:
        start, end = month_bounds(self.settings.timezone, now)
        with self.session_factory() as session:
            spent = int(
                session.scalar(
                    select(func.coalesce(func.sum(AICall.estimated_cost_micros), 0)).where(
                        AICall.created_at >= start,
                        AICall.created_at < end,
                        AICall.status.in_(("succeeded", "failed")),
                    )
                )
                or 0
            )
            reserved = int(
                session.scalar(
                    select(func.coalesce(func.sum(AICall.reserved_cost_micros), 0)).where(
                        AICall.created_at >= start,
                        AICall.created_at < end,
                        AICall.status == "reserved",
                    )
                )
                or 0
            )
            counts = dict(
                session.execute(
                    select(AICall.status, func.count(AICall.id))
                    .where(AICall.created_at >= start, AICall.created_at < end)
                    .group_by(AICall.status)
                ).all()
            )
            prompt_tokens = int(
                session.scalar(
                    select(func.coalesce(func.sum(AICall.prompt_tokens), 0)).where(
                        AICall.created_at >= start, AICall.created_at < end
                    )
                )
                or 0
            )
            completion_tokens = int(
                session.scalar(
                    select(func.coalesce(func.sum(AICall.completion_tokens), 0)).where(
                        AICall.created_at >= start, AICall.created_at < end
                    )
                )
                or 0
            )
        return UsageSummary(
            month_start=start,
            month_end=end,
            budget_micros=_cny_to_micros(self.settings.llm_monthly_budget_cny),
            spent_micros=spent,
            reserved_micros=reserved,
            calls_succeeded=int(counts.get("succeeded", 0)),
            calls_failed=int(counts.get("failed", 0)),
            calls_reserved=int(counts.get("reserved", 0)),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    def reserve_call(
        self,
        *,
        paper_id: int | None,
        kind: str,
        input_hash: str,
        prompt_version: str,
        input_chars: int,
        max_output_tokens: int,
    ) -> int:
        now = utcnow()
        summary = self.usage_summary(now)
        estimate = _estimate_micros(input_chars, max_output_tokens, self.settings)
        if summary.spent_micros + summary.reserved_micros + estimate > summary.budget_micros:
            retry_at = summary.month_end + timedelta(minutes=1)
            raise BudgetExceeded(
                f"本月 AI 预算已达上限（已用 ¥{summary.spent_cny:.2f} / 上限 ¥{summary.budget_cny:.2f}），"
                f"任务已延期到 {retry_at.isoformat()} 再试",
                retry_at=retry_at,
                spent_micros=summary.spent_micros,
                budget_micros=summary.budget_micros,
            )
        with self.session_factory() as session:
            call = AICall(
                paper_id=paper_id,
                kind=kind,
                model=self.settings.llm_model,
                prompt_version=prompt_version,
                input_hash=input_hash,
                status="reserved",
                reserved_cost_micros=estimate,
                estimated_cost_micros=0,
                created_at=now,
            )
            session.add(call)
            session.commit()
            return call.id

    def _finish_call_success(self, call_id: int, result: LLMResult) -> None:
        with self.session_factory() as session:
            call = session.get(AICall, call_id)
            if call is None:
                return
            call.status = "succeeded"
            call.request_id = result.request_id
            call.prompt_tokens = result.prompt_tokens
            call.completion_tokens = result.completion_tokens
            if result.prompt_tokens is not None and result.completion_tokens is not None:
                call.estimated_cost_micros = _micros_from_tokens(
                    result.prompt_tokens, result.completion_tokens, self.settings
                )
            else:
                call.estimated_cost_micros = call.reserved_cost_micros
            call.reserved_cost_micros = 0
            call.settled_at = utcnow()
            session.commit()

    def _finish_call_failure(
        self, call_id: int, error: str, result: LLMResult | None = None
    ) -> None:
        with self.session_factory() as session:
            call = session.get(AICall, call_id)
            if call is None:
                return
            call.status = "failed"
            call.error_code = error[:2000]
            if result is not None:
                call.request_id = result.request_id
                call.prompt_tokens = result.prompt_tokens
                call.completion_tokens = result.completion_tokens
                if result.prompt_tokens is not None and result.completion_tokens is not None:
                    call.estimated_cost_micros = _micros_from_tokens(
                        result.prompt_tokens, result.completion_tokens, self.settings
                    )
            call.reserved_cost_micros = 0
            call.settled_at = utcnow()
            session.commit()

    def release_stale_reservations(self, *, older_than_minutes: int = 10) -> int:
        cutoff = utcnow() - timedelta(minutes=older_than_minutes)
        released = 0
        with self.session_factory() as session:
            calls = list(
                session.scalars(
                    select(AICall).where(AICall.status == "reserved", AICall.created_at < cutoff)
                ).all()
            )
            for call in calls:
                call.status = "released"
                call.error_code = "stale_reservation_released_on_startup"
                call.reserved_cost_micros = 0
                call.settled_at = utcnow()
                released += 1
            session.commit()
        return released

    # ----------------------------------------------------------- quick review
    @staticmethod
    def _matched_topics(session: Session, paper_id: int) -> list[Topic]:
        stmt = (
            select(Topic)
            .join(TopicPaperMatch, TopicPaperMatch.topic_id == Topic.id)
            .where(TopicPaperMatch.paper_id == paper_id, Topic.is_active.is_(True))
            .order_by(Topic.id)
        )
        return list(session.scalars(stmt).all())

    def quick_input_hash(self, paper: Paper, topics: list[Topic]) -> str:
        payload = {
            "prompt_version": QUICK_PROMPT_VERSION,
            "model": self.settings.llm_model,
            "paper": {
                "title": paper.title,
                "abstract": paper.abstract or "",
                "journal": paper.journal.name if paper.journal else "",
            },
            "topics": [
                {
                    "id": t.id,
                    "name": t.name,
                    "description": t.description,
                    "relevance_hash": t.relevance_hash,
                }
                for t in sorted(topics, key=lambda x: x.id)
            ],
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def deep_input_hash(self, paper: Paper) -> str:
        payload = {
            "prompt_version": DEEP_PROMPT_VERSION,
            "model": self.settings.llm_model,
            "template": DEEP_TEMPLATE_CODE,
            "title": paper.title,
            "abstract": paper.abstract or "",
            "journal": paper.journal.name if paper.journal else "",
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def enqueue_pending_quick_reviews(self, *, respect_auto: bool = True) -> dict[str, Any]:
        if not self.configured:
            return {"enqueued": 0, "reason": "llm_api_key_not_configured"}
        if respect_auto and not self.settings.ai_auto_enabled:
            return {"enqueued": 0, "reason": "ai_auto_disabled"}
        if self.queue is None:
            return {"enqueued": 0, "reason": "queue_not_configured"}
        pending: list[tuple[int, str]] = []
        skipped_cached = 0
        with self.session_factory() as session:
            paper_ids = list(
                session.scalars(
                    select(TopicPaperMatch.paper_id)
                    .join(Topic, Topic.id == TopicPaperMatch.topic_id)
                    .where(Topic.is_active.is_(True))
                    .distinct()
                ).all()
            )
            for paper_id in paper_ids:
                paper = session.get(Paper, paper_id)
                if paper is None:
                    continue
                topics = self._matched_topics(session, paper_id)
                if not topics:
                    continue
                input_hash = self.quick_input_hash(paper, topics)
                quick = session.get(PaperQuickRead, paper_id)
                if quick is not None and quick.input_hash == input_hash:
                    cached_count = int(
                        session.scalar(
                            select(func.count(TopicRelevance.paper_id)).where(
                                TopicRelevance.paper_id == paper_id,
                                TopicRelevance.topic_id.in_([t.id for t in topics]),
                                TopicRelevance.input_hash == input_hash,
                            )
                        )
                        or 0
                    )
                    if cached_count == len(topics):
                        skipped_cached += 1
                        continue
                pending.append((paper_id, input_hash))
        enqueued = 0
        existing = 0
        for paper_id, input_hash in pending:
            job, created = self.queue.enqueue(
                "quick_review",
                {"paper_id": paper_id, "input_hash": input_hash},
                idempotency_key=f"quick:{paper_id}:{input_hash[:16]}",
                priority=5,
                max_attempts=3,
            )
            if created:
                enqueued += 1
            else:
                existing += 1
        result = {"pending": len(pending), "enqueued": enqueued, "already_queued": existing, "cached": skipped_cached}
        if enqueued:
            logger.info("Enqueued quick reviews: %s", result)
        return result

    def _validate_quick_payload(self, payload: QuickReviewPayload, topics: list[Topic]) -> None:
        expected = {t.id for t in topics}
        seen: set[int] = set()
        for item in payload.topics:
            if item.topic_id in seen:
                raise ValueError(f"duplicate topic_id {item.topic_id}")
            seen.add(item.topic_id)
        if seen != expected:
            raise ValueError(f"topic_ids mismatch: expected {sorted(expected)}, got {sorted(seen)}")

    async def review_paper_quick(self, paper_id: int, requested_hash: str | None = None) -> dict[str, Any]:
        if not self.configured:
            raise AIConfigError("未配置 DeepSeek API Key")
        with self.session_factory() as session:
            paper = session.get(Paper, paper_id)
            if paper is None:
                return {"status": "skipped", "reason": "paper_not_found"}
            topics = self._matched_topics(session, paper_id)
            if not topics:
                return {"status": "skipped", "reason": "no_active_topics"}
            input_hash = self.quick_input_hash(paper, topics)
            quick = session.get(PaperQuickRead, paper_id)
            if quick is not None and quick.input_hash == input_hash:
                cached_count = int(
                    session.scalar(
                        select(func.count(TopicRelevance.paper_id)).where(
                            TopicRelevance.paper_id == paper_id,
                            TopicRelevance.topic_id.in_([t.id for t in topics]),
                            TopicRelevance.input_hash == input_hash,
                        )
                    )
                    or 0
                )
                if cached_count == len(topics):
                    return {"status": "cached", "paper_id": paper_id}
            title = paper.title
            abstract = paper.abstract
            journal_name = paper.journal.name if paper.journal else ""
            cards = [
                {"id": t.id, "name": t.name, "description": t.description}
                for t in topics
            ]
            topic_ids = [t.id for t in topics]
        user_prompt = build_quick_user_prompt(
            title=title, abstract=abstract, journal_name=journal_name, topics=cards
        )
        max_tokens = self.settings.llm_quick_max_tokens
        call_id = self.reserve_call(
            paper_id=paper_id,
            kind="quick",
            input_hash=input_hash,
            prompt_version=QUICK_PROMPT_VERSION,
            input_chars=len(QUICK_SYSTEM_PROMPT) + len(user_prompt),
            max_output_tokens=max_tokens,
        )
        try:
            result = await self.llm.chat_json(
                system=QUICK_SYSTEM_PROMPT,
                user=user_prompt,
                model=self.settings.llm_model,
                max_tokens=max_tokens,
            )
        except LLMError as exc:
            self._finish_call_failure(call_id, f"LLMError {exc.code}: {exc}")
            if exc.retryable:
                raise
            raise PermanentJobError(f"LLM {exc.code}: {exc}") from exc
        try:
            parsed = parse_json_content(result.content)
            payload = QuickReviewPayload.model_validate(parsed)
            self._validate_quick_payload(payload, topics)
        except Exception as exc:
            self._finish_call_failure(call_id, f"{type(exc).__name__}: {exc}", result)
            raise AIResponseError(f"AI 输出校验失败：{exc}") from exc

        now = utcnow()
        input_quality = "abstract" if (abstract or "").strip() else "title_only"
        with self.session_factory() as session:
            quick = session.get(PaperQuickRead, paper_id)
            if quick is None:
                quick = PaperQuickRead(paper_id=paper_id)
                session.add(quick)
            quick.tldr_zh = payload.tldr_zh
            quick.tags_json = payload.tags
            quick.method_tags_json = payload.method_tags
            quick.confidence = "low" if input_quality == "title_only" else "normal"
            quick.input_quality = input_quality
            quick.input_hash = input_hash
            quick.model = self.settings.llm_model
            quick.prompt_version = QUICK_PROMPT_VERSION
            quick.generated_at = now
            session.execute(
                delete(TopicRelevance).where(
                    TopicRelevance.paper_id == paper_id,
                    TopicRelevance.topic_id.notin_(topic_ids),
                )
            )
            for item in payload.topics:
                row = session.get(TopicRelevance, (item.topic_id, paper_id))
                if row is None:
                    row = TopicRelevance(topic_id=item.topic_id, paper_id=paper_id)
                    session.add(row)
                row.score = int(item.score)
                row.label = score_label(int(item.score))
                row.reason = item.reason
                row.input_hash = input_hash
                row.model = self.settings.llm_model
                row.prompt_version = QUICK_PROMPT_VERSION
                row.generated_at = now
            call = session.get(AICall, call_id)
            if call is not None:
                call.status = "succeeded"
                call.request_id = result.request_id
                call.prompt_tokens = result.prompt_tokens
                call.completion_tokens = result.completion_tokens
                if result.prompt_tokens is not None and result.completion_tokens is not None:
                    call.estimated_cost_micros = _micros_from_tokens(
                        result.prompt_tokens, result.completion_tokens, self.settings
                    )
                else:
                    call.estimated_cost_micros = call.reserved_cost_micros
                call.reserved_cost_micros = 0
                call.settled_at = now
            session.commit()
        logger.info("Quick review saved paper=%s topics=%s score(s)=%s", paper_id, topic_ids, [t.score for t in payload.topics])
        return {
            "status": "reviewed",
            "paper_id": paper_id,
            "topics": [{"topic_id": t.topic_id, "score": t.score} for t in payload.topics],
        }

    # -------------------------------------------------------------- deep read
    def get_deep_read(self, session: Session, paper: Paper) -> PaperDeepRead | None:
        row = session.get(PaperDeepRead, (paper.id, DEEP_TEMPLATE_CODE))
        if row is None:
            return None
        if row.input_hash != self.deep_input_hash(paper):
            return None
        return row

    def enqueue_deep_read(self, paper_id: int) -> tuple[Any, bool]:
        if not self.configured:
            raise AIConfigError("请先在设置中配置 DeepSeek API Key")
        if self.queue is None:
            raise AIConfigError("任务队列未配置")
        with self.session_factory() as session:
            paper = session.get(Paper, paper_id)
            if paper is None:
                raise AIConfigError("论文不存在")
            input_hash = self.deep_input_hash(paper)
        return self.queue.enqueue(
            "deep_read",
            {"paper_id": paper_id, "input_hash": input_hash},
            idempotency_key=f"deep:{paper_id}:{input_hash[:16]}",
            priority=50,
            max_attempts=2,
        )

    async def review_deep_read(self, paper_id: int, template_code: str = DEEP_TEMPLATE_CODE) -> dict[str, Any]:
        if template_code != DEEP_TEMPLATE_CODE:
            raise PermanentJobError(f"未知深读模板：{template_code}")
        if not self.configured:
            raise AIConfigError("未配置 DeepSeek API Key")
        with self.session_factory() as session:
            paper = session.get(Paper, paper_id)
            if paper is None:
                return {"status": "skipped", "reason": "paper_not_found"}
            title = paper.title
            abstract = paper.abstract
            journal_name = paper.journal.name if paper.journal else ""
            input_hash = self.deep_input_hash(paper)
            existing = session.get(PaperDeepRead, (paper_id, template_code))
            if existing is not None and existing.input_hash == input_hash:
                return {"status": "cached", "paper_id": paper_id}
        user_prompt = build_deep_user_prompt(title=title, abstract=abstract, journal_name=journal_name)
        max_tokens = self.settings.llm_deep_max_tokens
        call_id = self.reserve_call(
            paper_id=paper_id,
            kind="deep",
            input_hash=input_hash,
            prompt_version=DEEP_PROMPT_VERSION,
            input_chars=len(DEEP_SYSTEM_PROMPT) + len(user_prompt),
            max_output_tokens=max_tokens,
        )
        try:
            result = await self.llm.chat_json(
                system=DEEP_SYSTEM_PROMPT,
                user=user_prompt,
                model=self.settings.llm_model,
                max_tokens=max_tokens,
            )
        except LLMError as exc:
            self._finish_call_failure(call_id, f"LLMError {exc.code}: {exc}")
            if exc.retryable:
                raise
            raise PermanentJobError(f"LLM {exc.code}: {exc}") from exc
        try:
            parsed = parse_json_content(result.content)
            payload = DeepReadPayload.model_validate(parsed)
        except Exception as exc:
            self._finish_call_failure(call_id, f"{type(exc).__name__}: {exc}", result)
            raise AIResponseError(f"AI 深读输出校验失败：{exc}") from exc
        now = utcnow()
        with self.session_factory() as session:
            row = session.get(PaperDeepRead, (paper_id, template_code))
            if row is None:
                row = PaperDeepRead(paper_id=paper_id, template_code=template_code)
                session.add(row)
            row.result_json = payload.model_dump()
            row.input_hash = input_hash
            row.model = self.settings.llm_model
            row.prompt_version = DEEP_PROMPT_VERSION
            row.generated_at = now
            call = session.get(AICall, call_id)
            if call is not None:
                call.status = "succeeded"
                call.request_id = result.request_id
                call.prompt_tokens = result.prompt_tokens
                call.completion_tokens = result.completion_tokens
                if result.prompt_tokens is not None and result.completion_tokens is not None:
                    call.estimated_cost_micros = _micros_from_tokens(
                        result.prompt_tokens, result.completion_tokens, self.settings
                    )
                else:
                    call.estimated_cost_micros = call.reserved_cost_micros
                call.reserved_cost_micros = 0
                call.settled_at = now
            session.commit()
        logger.info("Deep read saved paper=%s template=%s", paper_id, template_code)
        return {"status": "reviewed", "paper_id": paper_id, "template_code": template_code}
