from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base


class Journal(Base):
    __tablename__ = "journals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    short_name: Mapped[str] = mapped_column(String(64), nullable=False)
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    publisher: Mapped[str] = mapped_column(String(128), nullable=False)
    issn_print: Mapped[str | None] = mapped_column(String(16), nullable=True)
    issn_electronic: Mapped[str | None] = mapped_column(String(16), nullable=True)
    crossref_issn: Mapped[str] = mapped_column(String(16), nullable=False)
    discovery_source: Mapped[str] = mapped_column(String(32), nullable=False, default="crossref")
    rss_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_tracked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    catalog_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")

    papers: Mapped[list[Paper]] = relationship(back_populates="journal")  # type: ignore[name-defined]  # noqa: F821
    sync_state: Mapped[JournalSyncState | None] = relationship(  # type: ignore[name-defined]  # noqa: F821
        back_populates="journal", uselist=False, cascade="all, delete-orphan"
    )


class JournalSyncState(Base):
    __tablename__ = "journal_sync_state"

    journal_id: Mapped[int] = mapped_column(
        ForeignKey("journals.id", ondelete="CASCADE"), primary_key=True
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_new_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_fetched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_enriched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    journal: Mapped[Journal] = relationship(back_populates="sync_state")
