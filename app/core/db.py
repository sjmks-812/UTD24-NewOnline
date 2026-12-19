from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import PROJECT_ROOT, Settings


class Base(DeclarativeBase):
    pass


def _import_all_models() -> None:
    """Import model modules so every table is registered on Base.metadata."""
    import app.ai.models  # noqa: F401
    import app.catalog.models  # noqa: F401
    import app.digest.models  # noqa: F401
    import app.jobs.models  # noqa: F401
    import app.library.models  # noqa: F401
    import app.papers.models  # noqa: F401
    import app.topics.models  # noqa: F401


def create_engine_for(settings: Settings) -> Engine:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        settings.database_url,
        connect_args={"check_same_thread": False, "timeout": 30},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        # Large result sets (CSV/BibTeX export, analytics) otherwise spill to
        # SQLite temp files; some Windows sandbox/temp ACL setups reject those
        # with "unable to open database file". Keep sort temp data in memory.
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def _alembic_config(settings: Settings) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    return cfg


def run_migrations(settings: Settings) -> None:
    """Upgrade the local SQLite database to the latest schema revision."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    command.upgrade(_alembic_config(settings), "head")


def get_alembic_config(settings: Settings) -> Config:
    """Exposed for tests and maintenance scripts."""
    return _alembic_config(settings)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
