from __future__ import annotations

import threading
import time
import webbrowser

import uvicorn

from app.core.config import Settings


def main() -> None:
    settings = Settings()
    if settings.open_browser:
        url = f"http://{settings.host}:{settings.port}"

        def _open_browser() -> None:
            time.sleep(1.5)
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open_browser, daemon=True, name="open-browser").start()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    main()
