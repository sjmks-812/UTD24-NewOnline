from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.timeutil import utcnow
from app.library.models import PaperUserState
from app.papers.models import Paper


class LibraryService:
    """Single-user reading state. Kept separate from Paper so it can grow safely."""

    def __init__(self, session_factory: sessionmaker[Session]):
        self.session_factory = session_factory

    def set_read(self, paper_id: int, is_read: bool = True) -> bool:
        with self.session_factory() as session:
            if session.get(Paper, paper_id) is None:
                return False
            state = session.get(PaperUserState, paper_id)
            if state is None:
                state = PaperUserState(paper_id=paper_id, updated_at=utcnow())
                session.add(state)
            state.read_at = utcnow() if is_read else None
            state.updated_at = utcnow()
            session.commit()
            return True

    def set_saved(self, paper_id: int, is_saved: bool = True) -> bool:
        with self.session_factory() as session:
            if session.get(Paper, paper_id) is None:
                return False
            state = session.get(PaperUserState, paper_id)
            if state is None:
                state = PaperUserState(paper_id=paper_id, updated_at=utcnow())
                session.add(state)
            state.saved_at = utcnow() if is_saved else None
            state.updated_at = utcnow()
            session.commit()
            return True

    def set_read_many(self, paper_ids: Iterable[int], is_read: bool = True) -> int:
        """Mark several papers read/unread in a single transaction.

        Duplicate ids are collapsed and ids that do not exist are ignored. Existing papers
        get their ``PaperUserState`` row created or updated; ``saved_at`` is never touched.
        Returns the number of distinct existing papers whose state was written (a paper
        already in the target read state is still written, e.g. its ``updated_at`` changes).
        An empty input returns 0 without opening a transaction.
        """
        unique_ids = list(dict.fromkeys(int(paper_id) for paper_id in paper_ids))
        if not unique_ids:
            return 0
        now = utcnow()
        with self.session_factory() as session:
            existing_ids = set(
                session.scalars(select(Paper.id).where(Paper.id.in_(unique_ids))).all()
            )
            if not existing_ids:
                return 0
            states = {
                state.paper_id: state
                for state in session.scalars(
                    select(PaperUserState).where(PaperUserState.paper_id.in_(existing_ids))
                ).all()
            }
            read_at = now if is_read else None
            for paper_id in sorted(existing_ids):
                state = states.get(paper_id)
                if state is None:
                    state = PaperUserState(paper_id=paper_id, updated_at=now)
                    session.add(state)
                state.read_at = read_at
                state.updated_at = now
            session.commit()
            return len(existing_ids)
