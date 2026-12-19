from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.ingestion.service import IngestionService
from app.jobs.queue import JobQueue
from app.jobs.scheduler import AppScheduler
from app.jobs.worker import Worker


@dataclass
class Runtime:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    queue: JobQueue
    ingestion: IngestionService
    worker: Worker | None = None
    scheduler: AppScheduler | None = None

    def session(self) -> Session:
        return self.session_factory()
