from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,  # never inherit the developer's real .env (API key / SMTP credentials)
        data_dir=tmp_path / "data",
        env_file_path=tmp_path / ".env",
        enable_scheduler=False,
        enable_worker=False,
        auto_backfill_on_empty=False,
        auto_daily_catchup=False,
        http_max_retries=0,
        crossref_mailto="test@example.org",
        openalex_mailto="test@example.org",
    )


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def runtime(app, client: TestClient):
    """Runtime with migrations done, catalog seeded and background disabled."""
    return app.state.runtime
