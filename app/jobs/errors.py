from __future__ import annotations

from datetime import datetime


class DeferredJob(Exception):
    """Keep the job queued and try again at ``retry_at`` without consuming an attempt."""

    def __init__(self, message: str, *, retry_at: datetime):
        super().__init__(message)
        self.retry_at = retry_at


class PermanentJobError(Exception):
    """A job failure that should not be retried (bad config, invalid request, ...)."""
