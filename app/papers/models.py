from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base


class Paper(Base):
    __tablename__ = "papers"
    __table_args__ = (
        Index("ix_papers_journal_online", "journal_id", "online_date"),
        Index("ix_papers_research_online", "is_research", "online_date"),
        Index("ix_papers_online_date", "online_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    doi: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    journal_id: Mapped[int] = mapped_column(
        ForeignKey("journals.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    abstract: Mapped[str | None] = mapped_column(Text, nullable=True)
    abstract_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    has_abstract: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    abstract_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    item_type_raw: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_research: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    online_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    online_date_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    online_date_precision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    print_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    volume: Mapped[str | None] = mapped_column(String(32), nullable=True)
    issue: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pages: Mapped[str | None] = mapped_column(String(64), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    metadata_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    journal: Mapped[Journal] = relationship(back_populates="papers")  # type: ignore[name-defined]  # noqa: F821
    authors: Mapped[list[PaperAuthor]] = relationship(
        back_populates="paper",
        cascade="all, delete-orphan",
        order_by="PaperAuthor.position",
    )
    sources: Mapped[list[PaperSource]] = relationship(
        back_populates="paper", cascade="all, delete-orphan"
    )
    quick_read: Mapped[PaperQuickRead | None] = relationship(  # type: ignore[name-defined]  # noqa: F821
        back_populates="paper", uselist=False, cascade="all, delete-orphan"
    )
    deep_reads: Mapped[list[PaperDeepRead]] = relationship(  # type: ignore[name-defined]  # noqa: F821
        back_populates="paper", cascade="all, delete-orphan"
    )
    relevance_rows: Mapped[list[TopicRelevance]] = relationship(  # type: ignore[name-defined]  # noqa: F821
        back_populates="paper", cascade="all, delete-orphan"
    )
    user_state: Mapped[PaperUserState | None] = relationship(  # type: ignore[name-defined]  # noqa: F821
        back_populates="paper", uselist=False, cascade="all, delete-orphan"
    )


class PaperAuthor(Base):
    __tablename__ = "paper_authors"
    __table_args__ = (UniqueConstraint("paper_id", "position", name="uq_paper_author_position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    paper_id: Mapped[int] = mapped_column(
        ForeignKey("papers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    given_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    family_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    orcid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    affiliation_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    paper: Mapped[Paper] = relationship(back_populates="authors")


class PaperSource(Base):
    __tablename__ = "paper_sources"
    __table_args__ = (
        UniqueConstraint(
            "paper_id", "source_name", "source_record_id", name="uq_paper_source_identity"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    paper_id: Mapped[int] = mapped_column(
        ForeignKey("papers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_name: Mapped[str] = mapped_column(String(32), nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    paper: Mapped[Paper] = relationship(back_populates="sources")
