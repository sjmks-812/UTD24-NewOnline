from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from app.core.config import Settings


def setup_logging(settings: Settings) -> None:
    """Configure console + rotating file logs under the data directory."""
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    # Avoid duplicated handlers when the app is re-created in tests/reloads.
    for handler in list(root.handlers):
        if getattr(handler, "_utd_radar_handler", False):
            root.removeHandler(handler)
            handler.close()

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        settings.logs_dir / "app.log",
        maxBytes=2_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    file_handler._utd_radar_handler = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)

    if not any(getattr(h, "_utd_radar_console", False) for h in root.handlers):
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(fmt)
        stream._utd_radar_console = True  # type: ignore[attr-defined]
        root.addHandler(stream)

    # httpx logs every request at INFO; keep our app logs readable.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
