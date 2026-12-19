from __future__ import annotations

from datetime import datetime

from app.jobs.errors import DeferredJob, PermanentJobError


class LLMError(RuntimeError):
    def __init__(self, message: str, *, code: str, retryable: bool, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status_code = status_code


class AIConfigError(PermanentJobError):
    """Missing or unusable LLM configuration."""


class AIResponseError(RuntimeError):
    """The model returned content that did not satisfy our JSON schema."""


class BudgetExceeded(DeferredJob):
    def __init__(
        self, message: str, *, retry_at: datetime, spent_micros: int = 0, budget_micros: int = 0
    ):
        super().__init__(message, retry_at=retry_at)
        self.spent_micros = spent_micros
        self.budget_micros = budget_micros
