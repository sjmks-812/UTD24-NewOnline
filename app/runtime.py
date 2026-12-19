from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.ai.service import AIService
from app.core.config import Settings
from app.digest.mailer import SMTPMailer
from app.digest.service import DigestService
from app.ingestion.service import IngestionService
from app.jobs.queue import JobQueue
from app.jobs.scheduler import AppScheduler
from app.jobs.worker import Worker
from app.library.service import LibraryService
from app.topics.service import TopicService


@dataclass
class Runtime:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    queue: JobQueue
    ingestion: IngestionService
    topics: TopicService | None = None
    ai: AIService | None = None
    library: LibraryService | None = None
    mailer: SMTPMailer | None = None
    digest: DigestService | None = None
    worker: Worker | None = None
    scheduler: AppScheduler | None = None

    def session(self) -> Session:
        return self.session_factory()
