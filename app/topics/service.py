from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.models import PaperQuickRead
from app.catalog.models import Journal
from app.core.timeutil import utcnow
from app.papers.models import Paper
from app.topics.models import Topic, TopicJournal, TopicPaperMatch, TopicRelevance
from app.topics.rules import evaluate_rules, make_slug, parse_keywords, relevance_hash, rule_hash

logger = logging.getLogger(__name__)


class TopicValidationError(ValueError):
    pass


@dataclass
class TopicStats:
    topic_id: int
    matched: int = 0
    assessed: int = 0
    high: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"topic_id": self.topic_id, "matched": self.matched, "assessed": self.assessed, "high": self.high}


class TopicService:
    def __init__(self, session_factory: sessionmaker[Session]):
        self.session_factory = session_factory

    # ------------------------------------------------------------------ writes
    def create_topic(
        self,
        *,
        name: str,
        description: str = "",
        include_keywords: str | list[str] | None = None,
        exclude_keywords: str | list[str] | None = None,
        push_threshold: int = 80,
        is_active: bool = True,
        journal_codes: list[str] | None = None,
    ) -> Topic:
        name = (name or "").strip()
        if not name:
            raise TopicValidationError("主题名称不能为空")
        if len(name) > 120:
            raise TopicValidationError("主题名称最多 120 个字符")
        includes = parse_keywords(include_keywords)
        excludes = parse_keywords(exclude_keywords)
        if not includes:
            raise TopicValidationError("至少填写一个包含关键词（用于规则初筛）")
        push_threshold = max(0, min(100, int(push_threshold)))
        now = utcnow()
        with self.session_factory() as session:
            slug = self._unique_slug(session, name)
            topic = Topic(
                slug=slug,
                name=name,
                description=(description or "").strip(),
                include_keywords_json=includes,
                exclude_keywords_json=excludes,
                push_threshold=push_threshold,
                is_active=bool(is_active),
                relevance_hash=relevance_hash(name, description),
                rule_version=rule_hash(includes, excludes),
                created_at=now,
                updated_at=now,
            )
            self._set_journals(session, topic, journal_codes or [])
            session.add(topic)
            session.commit()
            topic_id = topic.id
        self.rebuild_matches(topic_id=topic_id, force_invalidate=True)
        with self.session_factory() as session:
            fresh = session.get(Topic, topic_id)
            assert fresh is not None
            return fresh

    def update_topic(
        self,
        topic_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
        include_keywords: str | list[str] | None = None,
        exclude_keywords: str | list[str] | None = None,
        push_threshold: int | None = None,
        is_active: bool | None = None,
        journal_codes: list[str] | None = None,
    ) -> Topic:
        with self.session_factory() as session:
            topic = session.get(Topic, topic_id)
            if topic is None:
                raise TopicValidationError("主题不存在")
            old_rel = topic.relevance_hash
            old_rule = topic.rule_version
            if name is not None:
                name = name.strip()
                if not name:
                    raise TopicValidationError("主题名称不能为空")
                topic.name = name[:120]
            if description is not None:
                topic.description = description.strip()
            if include_keywords is not None:
                includes = parse_keywords(include_keywords)
                if not includes:
                    raise TopicValidationError("至少填写一个包含关键词（用于规则初筛）")
                topic.include_keywords_json = includes
            if exclude_keywords is not None:
                topic.exclude_keywords_json = parse_keywords(exclude_keywords)
            if push_threshold is not None:
                topic.push_threshold = max(0, min(100, int(push_threshold)))
            if is_active is not None:
                topic.is_active = bool(is_active)
            if journal_codes is not None:
                self._set_journals(session, topic, journal_codes)
            topic.relevance_hash = relevance_hash(topic.name, topic.description)
            topic.rule_version = rule_hash(topic.include_keywords_json, topic.exclude_keywords_json)
            topic.updated_at = utcnow()
            relevance_changed = topic.relevance_hash != old_rel
            rules_changed = topic.rule_version != old_rule
            session.commit()
        if relevance_changed or rules_changed:
            self.rebuild_matches(topic_id=topic_id, force_invalidate=relevance_changed)
        with self.session_factory() as session:
            fresh = session.get(Topic, topic_id)
            if fresh is None:
                raise TopicValidationError("主题不存在")
            return fresh

    def delete_topic(self, topic_id: int) -> bool:
        with self.session_factory() as session:
            topic = session.get(Topic, topic_id)
            if topic is None:
                return False
            session.delete(topic)
            session.commit()
            return True

    # ------------------------------------------------------------- rule engine
    def rebuild_matches(
        self, *, topic_id: int | None = None, force_invalidate: bool = False
    ) -> dict[int, dict[str, int]]:
        """Recompute keyword matches and invalidate stale AI results."""
        now = utcnow()
        summary: dict[int, dict[str, int]] = {}
        with self.session_factory() as session:
            stmt = select(Topic).order_by(Topic.id)
            if topic_id is not None:
                stmt = stmt.where(Topic.id == topic_id)
            topics = list(session.scalars(stmt).all())
            if not topics:
                return summary
            # Reuse one scan of paper text for all topics.
            paper_rows = list(
                session.execute(
                    select(Paper.id, Paper.journal_id, Paper.title, Paper.abstract).where(
                        Paper.is_research.is_(True)
                    )
                ).all()
            )
            for topic in topics:
                old_ids = set(
                    session.scalars(
                        select(TopicPaperMatch.paper_id).where(TopicPaperMatch.topic_id == topic.id)
                    ).all()
                )
                allowed_journals = {tj.journal_id for tj in topic.journals}
                new_rows: list[TopicPaperMatch] = []
                for paper_id, journal_id, title, abstract in paper_rows:
                    if allowed_journals and journal_id not in allowed_journals:
                        continue
                    result = evaluate_rules(
                        title=title,
                        abstract=abstract,
                        include_keywords=topic.include_keywords_json or [],
                        exclude_keywords=topic.exclude_keywords_json or [],
                    )
                    if result.passed:
                        new_rows.append(
                            TopicPaperMatch(
                                topic_id=topic.id,
                                paper_id=paper_id,
                                matched_terms_json=list(result.matched_terms),
                                rule_version=topic.rule_version,
                                evaluated_at=now,
                            )
                        )
                new_ids = {row.paper_id for row in new_rows}
                session.execute(delete(TopicPaperMatch).where(TopicPaperMatch.topic_id == topic.id))
                session.add_all(new_rows)
                session.flush()
                affected = (old_ids | new_ids) if force_invalidate else (old_ids ^ new_ids)
                if affected:
                    # Invalidate cached AI results for affected papers. Relevance is
                    # per-topic; a changed match set means the per-paper quick review
                    # prompt (which carries all matched topics) must be regenerated.
                    session.execute(delete(PaperQuickRead).where(PaperQuickRead.paper_id.in_(affected)))
                    session.execute(delete(TopicRelevance).where(TopicRelevance.paper_id.in_(affected)))
                summary[topic.id] = {
                    "matched": len(new_ids),
                    "invalidated": len(affected),
                    "added": len(new_ids - old_ids),
                    "removed": len(old_ids - new_ids),
                }
            session.commit()
        if summary:
            logger.info("Rebuilt topic matches: %s", {k: v["matched"] for k, v in summary.items()})
        return summary

    # ---------------------------------------------------------------- queries
    def list_topics(self, session: Session, *, active_only: bool = False) -> list[Topic]:
        stmt = select(Topic).order_by(Topic.is_active.desc(), Topic.id.asc())
        if active_only:
            stmt = stmt.where(Topic.is_active.is_(True))
        return list(session.scalars(stmt).all())

    def get_topic(self, session: Session, topic_id: int) -> Topic | None:
        return session.get(Topic, topic_id)

    def get_topic_with_details(self, session: Session, topic_id: int) -> Topic | None:
        from sqlalchemy.orm import selectinload

        stmt = (
            select(Topic)
            .where(Topic.id == topic_id)
            .options(selectinload(Topic.journals))
        )
        return session.scalar(stmt)

    def stats_for_topic(self, session: Session, topic: Topic) -> TopicStats:
        matched = int(
            session.scalar(
                select(func.count(TopicPaperMatch.paper_id)).where(TopicPaperMatch.topic_id == topic.id)
            )
            or 0
        )
        assessed = int(
            session.scalar(
                select(func.count(TopicRelevance.paper_id)).where(TopicRelevance.topic_id == topic.id)
            )
            or 0
        )
        high = int(
            session.scalar(
                select(func.count(TopicRelevance.paper_id)).where(
                    TopicRelevance.topic_id == topic.id,
                    TopicRelevance.score >= topic.push_threshold,
                )
            )
            or 0
        )
        return TopicStats(topic_id=topic.id, matched=matched, assessed=assessed, high=high)

    def pending_count(self, session: Session, topic: Topic) -> int:
        stats = self.stats_for_topic(session, topic)
        return max(0, stats.matched - stats.assessed)

    # --------------------------------------------------------------- internal
    @staticmethod
    def _unique_slug(session: Session, name: str) -> str:
        base = make_slug(name, fallback=f"topic-{uuid.uuid4().hex[:6]}")
        candidate = base
        counter = 2
        while session.scalar(select(Topic.id).where(Topic.slug == candidate)) is not None:
            suffix = f"-{counter}"
            candidate = f"{base[:60 - len(suffix)]}{suffix}"
            counter += 1
        return candidate

    @staticmethod
    def _set_journals(session: Session, topic: Topic, journal_codes: list[str]) -> None:
        codes = [c.strip() for c in journal_codes if c and c.strip()]
        if not codes:
            topic.journals = []
            return
        journals = list(session.scalars(select(Journal).where(Journal.code.in_(codes))).all())
        found = {j.code for j in journals}
        unknown = sorted(set(codes) - found)
        if unknown:
            raise TopicValidationError(f"未知期刊代码：{', '.join(unknown)}")
        topic.journals = [TopicJournal(journal_id=j.id) for j in journals]
