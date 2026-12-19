from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.ai.service import AIService
from app.api.routes import router as api_router
from app.catalog.repository import sync_catalog
from app.core.config import Settings
from app.core.db import create_engine_for, make_session_factory, run_migrations
from app.core.logging import setup_logging
from app.digest.mailer import SMTPMailer
from app.digest.service import DigestService
from app.ingestion.service import IngestionService
from app.jobs.dispatch import ensure_startup_jobs, ensure_weekly_digest_catchup
from app.jobs.handlers import JobHandlers
from app.jobs.queue import JobQueue
from app.jobs.scheduler import AppScheduler
from app.jobs.worker import Worker
from app.library.service import LibraryService
from app.runtime import Runtime
from app.topics.service import TopicService
from app.web.analytics_routes import router as analytics_router
from app.web.routes import router as web_router
from app.web.settings_routes import router as settings_router
from app.web.topic_routes import router as topic_router

logger = logging.getLogger(__name__)

WEB_STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(settings)
        logger.info("Starting %s %s", settings.app_name, settings.app_version)
        logger.info("Data directory: %s", settings.data_dir)
        run_migrations(settings)
        engine = create_engine_for(settings)
        session_factory = make_session_factory(engine)
        with session_factory() as session:
            journal_count = sync_catalog(session)
        logger.info("Journal catalog synced: %s journals", journal_count)

        queue = JobQueue(session_factory)
        ingestion = IngestionService(settings, session_factory)
        topic_service = TopicService(session_factory)
        ai_service = AIService(settings, session_factory, queue=queue)
        library_service = LibraryService(session_factory)
        mailer = SMTPMailer(settings)
        digest_service = DigestService(settings, session_factory, mailer=mailer)
        handler_map = JobHandlers(
            settings,
            session_factory,
            ingestion,
            topic_service=topic_service,
            ai_service=ai_service,
            digest_service=digest_service,
        ).mapping()
        worker = Worker(queue, handler_map, settings) if settings.enable_worker else None
        scheduler = AppScheduler(settings, queue) if settings.enable_scheduler else None

        runtime = Runtime(
            settings=settings,
            engine=engine,
            session_factory=session_factory,
            queue=queue,
            ingestion=ingestion,
            topics=topic_service,
            ai=ai_service,
            library=library_service,
            mailer=mailer,
            digest=digest_service,
            worker=worker,
            scheduler=scheduler,
        )
        app.state.runtime = runtime
        app.state.startup_actions = []

        if worker is not None:
            recovered = queue.recover_orphaned_jobs()
            if recovered:
                logger.info("Recovered %s orphaned jobs from previous run", recovered)
            released = ai_service.release_stale_reservations()
            if released:
                logger.info("Released %s stale AI reservations", released)
            worker.start()
        if scheduler is not None:
            scheduler.start()
        if worker is not None:
            app.state.startup_actions = ensure_startup_jobs(settings, queue, session_factory)
            if ai_service.configured:
                try:
                    ai_service.enqueue_pending_quick_reviews()
                except Exception:
                    logger.exception("Startup pending AI enqueue failed")
            try:
                app.state.startup_actions += ensure_weekly_digest_catchup(
                    settings, queue, session_factory
                )
            except Exception:
                logger.exception("Startup weekly digest catch-up failed")
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown()
            if worker is not None:
                await worker.stop(timeout=15.0)
            engine.dispose()
            logger.info("Application stopped")

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version or __version__,
        description="Self-hosted UTD24 online-first literature radar.",
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=str(WEB_STATIC_DIR)), name="static")
    app.include_router(web_router)
    app.include_router(topic_router)
    app.include_router(analytics_router)
    app.include_router(settings_router)
    app.include_router(api_router)
    return app


app = create_app()
