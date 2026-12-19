from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base


class Topic(Base):
    __tablename__ = "topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    include_keywords_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    exclude_keywords_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    push_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=80)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    relevance_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rule_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    journals: Mapped[list[TopicJournal]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )
    matches: Mapped[list[TopicPaperMatch]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )
    relevance_rows: Mapped[list[TopicRelevance]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )


class TopicJournal(Base):
    __tablename__ = "topic_journals"

    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True)
    journal_id: Mapped[int] = mapped_column(
        ForeignKey("journals.id", ondelete="CASCADE"), primary_key=True
    )

    topic: Mapped[Topic] = relationship(back_populates="journals")


class TopicPaperMatch(Base):
    """A paper that passed the keyword prefilter for a topic (an AI candidate)."""

    __tablename__ = "topic_paper_matches"
    __table_args__ = (Index("ix_topic_matches_paper", "paper_id", "topic_id"),)

    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True)
    paper_id: Mapped[int] = mapped_column(ForeignKey("papers.id", ondelete="CASCADE"), primary_key=True)
    matched_terms_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    rule_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    topic: Mapped[Topic] = relationship(back_populates="matches")
    paper: Mapped[Paper] = relationship()  # type: ignore[name-defined]  # noqa: F821


class TopicRelevance(Base):
    """Current AI relevance score/reason for a (topic, paper) pair."""

    __tablename__ = "topic_relevance"
    __table_args__ = (Index("ix_topic_relevance_topic_score", "topic_id", "score"),)

    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id", ondelete="CASCADE"), primary_key=True)
    paper_id: Mapped[int] = mapped_column(ForeignKey("papers.id", ondelete="CASCADE"), primary_key=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(80), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(40), nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    topic: Mapped[Topic] = relationship(back_populates="relevance_rows")
    paper: Mapped[Paper] = relationship(back_populates="relevance_rows")  # type: ignore[name-defined]  # noqa: F821
