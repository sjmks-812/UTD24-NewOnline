from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from app.core.config import Settings

_KEY_RE = re.compile(r"^UTD_[A-Z0-9_]+$")

# Fields editable from the UI. Values are written to the local .env so they
# survive a restart; secrets never go into SQLite or version control.
EDITABLE_SETTINGS = {
    "llm_api_key",
    "llm_base_url",
    "llm_model",
    "llm_monthly_budget_cny",
    "llm_input_price_per_million_cny",
    "llm_output_price_per_million_cny",
    "llm_thinking_enabled",
    "ai_auto_enabled",
    "email_smtp_host",
    "email_smtp_port",
    "email_smtp_security",
    "email_smtp_username",
    "email_smtp_password",
    "email_from",
    "email_to",
    "digest_enabled",
    "weekly_digest_day",
    "weekly_digest_hour",
    "weekly_digest_minute",
    "daily_ingest_hour",
    "daily_ingest_minute",
}


def field_to_env(field: str) -> str:
    return "UTD_" + field.upper()


def _quote(value: str) -> str:
    if value == "":
        return ""
    if re.search(r"[\s#\"']", value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")
        return f'"{escaped}"'
    return value.replace("\n", " ").replace("\r", " ")


def update_env_file(path: Path, updates: dict[str, str]) -> None:
    """Update/append keys in a dotenv file while preserving comments and ordering."""
    for key in updates:
        if not _KEY_RE.match(key):
            raise ValueError(f"invalid env key: {key}")
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={_quote(remaining.pop(key))}")
                continue
        new_lines.append(line)
    for key, value in remaining.items():
        new_lines.append(f"{key}={_quote(value)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text("\n".join(new_lines).rstrip("\n") + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _coerce(field: str, value: Any, current: Any) -> Any:
    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on", "enabled"}
    if isinstance(current, int) and not isinstance(current, bool):
        return int(value)
    if isinstance(current, float):
        return float(value)
    return str(value).strip() if isinstance(value, str) else value


def save_settings(settings: Settings, updates: dict[str, Any]) -> list[str]:
    """Persist editable fields to .env and apply them to the live Settings object."""
    cleaned: dict[str, Any] = {}
    env_updates: dict[str, str] = {}
    for field, value in updates.items():
        if field not in EDITABLE_SETTINGS:
            raise ValueError(f"setting is not editable: {field}")
        if value is None:
            continue
        coerced = _coerce(field, value, getattr(settings, field))
        cleaned[field] = coerced
        env_updates[field_to_env(field)] = str(coerced)
    update_env_file(settings.env_file_path, env_updates)
    for field, value in cleaned.items():
        setattr(settings, field, value)
    return sorted(cleaned.keys())


def mask_secret(value: str, *, visible_tail: int = 4) -> str:
    if not value:
        return ""
    return "••••••••" + (value[-visible_tail:] if len(value) > visible_tail else "")
