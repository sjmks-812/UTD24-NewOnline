from __future__ import annotations

from datetime import timedelta

from app.core.timeutil import utcnow
from app.jobs.dispatch import enqueue_backfill, ensure_startup_jobs
from app.jobs.worker import Worker


def test_queue_enqueue_is_idempotent_and_claim_orders_by_priority(runtime):
    q = runtime.queue
    job_a, created_a = q.enqueue("backfill", {"x": 1}, idempotency_key="same-key", priority=1)
    assert created_a is True
    job_a2, created_a2 = q.enqueue("backfill", {"x": 2}, idempotency_key="same-key", priority=99)
    assert created_a2 is False and job_a2.id == job_a.id
    job_b, _ = q.enqueue("daily_ingest", {}, idempotency_key="other-key", priority=5)
    claimed = q.claim_next()
    assert claimed is not None and claimed.id == job_b.id
    assert claimed.attempts == 1
    # While job_b is running, next claim picks the lower-priority queued job_a.
    claimed2 = q.claim_next()
    assert claimed2 is not None and claimed2.id == job_a.id
    assert q.claim_next() is None


def test_queue_retries_then_fails(runtime):
    q = runtime.queue
    job, _ = q.enqueue("test", {}, idempotency_key="retry-key", max_attempts=2)
    first = q.claim_next()
    assert first is not None and first.id == job.id
    q.fail(job.id, "first error")
    after_first = q.get(job.id)
    assert after_first is not None and after_first.status == "queued" and after_first.attempts == 1
    assert q.claim_next() is None  # backoff makes it not yet available
    with runtime.session() as session:
        stored = session.get(type(after_first), job.id)
        stored.available_at = utcnow() - timedelta(seconds=1)
        session.commit()
    second = q.claim_next()
    assert second is not None and second.id == job.id and second.attempts == 2
    q.fail(job.id, "second error")
    final = q.get(job.id)
    assert final is not None and final.status == "failed" and "second error" in (final.last_error or "")


async def test_worker_runs_handler_and_records_result(runtime, settings):
    q = runtime.queue
    q.enqueue("noop", {"value": 7}, idempotency_key="noop-1")

    async def handler(job, progress):
        progress({"phase": "working", "index": 1, "total": 1})
        return {"answer": job.payload_json["value"] * 6}

    worker = Worker(q, {"noop": handler}, settings)
    processed = await worker.run_until_idle()
    assert processed == 1
    job = q.get(1)
    assert job is not None
    assert job.status == "succeeded"
    assert job.result_json == {"answer": 42}
    assert job.progress_json == {"phase": "working", "index": 1, "total": 1}
    assert q.claim_next() is None


async def test_worker_records_crash_and_requeues(runtime, settings):
    q = runtime.queue
    q.enqueue("boom", {}, idempotency_key="boom-1", max_attempts=2)

    async def handler(job, progress):
        raise RuntimeError("handler exploded")

    worker = Worker(q, {"boom": handler}, settings)
    await worker.run_until_idle()
    job = q.get(1)
    assert job is not None and job.status == "queued" and "handler exploded" in (job.last_error or "")


def test_startup_auto_queues_backfill_for_empty_database(runtime, settings):
    queued_settings = settings.model_copy(
        update={"auto_backfill_on_empty": True, "auto_daily_catchup": True}
    )
    actions = ensure_startup_jobs(queued_settings, runtime.queue, runtime.session_factory)
    assert len(actions) == 1
    assert actions[0]["action"] == "auto_backfill"
    job = runtime.queue.get(actions[0]["job_id"])
    assert job is not None and job.type == "backfill"
    payload = job.payload_json
    assert payload["end_date"] == queued_settings_timezone_today(queued_settings)
    # Idempotent: second startup does not queue another backfill.
    again = ensure_startup_jobs(queued_settings, runtime.queue, runtime.session_factory)
    assert again == []
    assert enqueue_backfill(queued_settings, runtime.queue)[1] is False


def queued_settings_timezone_today(settings) -> str:
    from app.core.timeutil import local_today

    return local_today(settings.timezone).isoformat()
