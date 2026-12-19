from __future__ import annotations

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
