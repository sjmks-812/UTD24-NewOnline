from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.config import Settings
from app.jobs.errors import DeferredJob, PermanentJobError
from app.jobs.queue import JobQueue, JobSnapshot

logger = logging.getLogger(__name__)

JobHandler = Callable[[JobSnapshot, Callable[[dict[str, Any]], None]], Awaitable[dict[str, Any]]]


class Worker:
    """In-process asyncio worker consuming the durable jobs table."""

    def __init__(
        self,
        queue: JobQueue,
        handlers: dict[str, JobHandler],
        settings: Settings,
    ):
        self.queue = queue
        self.handlers = handlers
        self.settings = settings
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._current_job_id: int | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="utd24-worker")

    async def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("Worker did not stop in %.1fs; cancelling current task", timeout)
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            self._task = None

    async def _run(self) -> None:
        while not self._stop.is_set():
            job = self.queue.claim_next()
            if job is None:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self.settings.worker_poll_interval_seconds
                    )
                except asyncio.TimeoutError:
                    pass
                continue
            await self.execute_job(job)

    async def execute_job(self, job: JobSnapshot) -> None:
        self._current_job_id = job.id
        handler = self.handlers.get(job.type)
        if handler is None:
            self.queue.fail(job.id, f"Unknown job type: {job.type}", retryable=False)
            self._current_job_id = None
            return

        def progress(update: dict[str, Any]) -> None:
            self.queue.update_progress(job.id, update)

        try:
            result = await handler(job, progress)
        except asyncio.CancelledError:
            self.queue.fail(job.id, "Worker cancelled during job execution", retryable=True)
            raise
        except DeferredJob as exc:
            self.queue.defer(job.id, retry_at=exc.retry_at, note=str(exc))
        except PermanentJobError as exc:
            self.queue.fail(job.id, f"{type(exc).__name__}: {exc}", retryable=False)
        except Exception as exc:  # keep the worker alive, record failure
            logger.exception("Job #%s %s crashed", job.id, job.type)
            self.queue.fail(job.id, f"{type(exc).__name__}: {exc}", retryable=True)
        else:
            self.queue.succeed(job.id, result)
        finally:
            self._current_job_id = None

    async def run_until_idle(self, *, max_jobs: int = 100) -> int:
        """Useful for tests and CLI one-shot runs (worker must not be started)."""
        processed = 0
        while processed < max_jobs:
            job = self.queue.claim_next()
            if job is None:
                break
            await self.execute_job(job)
            processed += 1
        return processed
