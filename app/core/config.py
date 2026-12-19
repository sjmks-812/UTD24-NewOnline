from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Application settings.

    All environment variables use the ``UTD_`` prefix.  Local secrets and
    machine-specific paths live in the untracked ``.env`` file.
    """

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        env_prefix="UTD_",
        extra="ignore",
    )

    app_name: str = "UTD24 Radar"
    app_version: str = "0.1.0.dev0"
    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=1024, le=65535)
    data_dir: Path = PROJECT_ROOT / "data"
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"
    open_browser: bool = False

    # Ingestion
    backfill_days: int = Field(default=90, ge=1, le=365)
    incremental_lookback_days: int = Field(default=7, ge=1, le=60)
    daily_ingest_hour: int = Field(default=7, ge=0, le=23)
    daily_ingest_minute: int = Field(default=0, ge=0, le=59)
    crossref_mailto: str = ""
    openalex_mailto: str = ""
    user_agent: str = "UTD24Radar/0.1"
    http_timeout_seconds: float = Field(default=30.0, gt=0)
    http_max_retries: int = Field(default=3, ge=0, le=10)
    http_trust_env: bool = False
    auto_backfill_on_empty: bool = True
    auto_daily_catchup: bool = True

    # Background processing
    enable_scheduler: bool = True
    enable_worker: bool = True
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    job_lease_minutes: int = Field(default=60, ge=1)

    @field_validator("data_dir", mode="before")
    @classmethod
    def _resolve_data_dir(cls, value: object) -> Path:
        path = Path(str(value)).expanduser()
        if not path.is_absolute():
            path = (PROJECT_ROOT / path).resolve()
        return path

    @property
    def database_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def database_url(self) -> str:
        # as_posix() keeps SQLAlchemy's sqlite URL valid on Windows.
        return f"sqlite:///{self.database_path.as_posix()}"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def resolved_user_agent(self) -> str:
        contact = self.crossref_mailto or self.openalex_mailto
        if contact:
            return f"{self.user_agent} (mailto:{contact})"
        return self.user_agent
