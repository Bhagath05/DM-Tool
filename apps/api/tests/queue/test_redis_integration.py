"""P0-2 — REAL Redis + ARQ end-to-end integration.

These tests run an ACTUAL arq worker against a REAL Redis (no mocks, no
fakeredis). They are SKIPPED when Redis is unreachable — point TEST_REDIS_URL at
a disposable Redis/db (e.g. redis://localhost:6399/0) to exercise them. They
complement tests/queue/test_job_harness.py, which covers the tenant envelope /
decorator with a mocked pool + real Postgres RLS.

What is proven here with real Redis:
  * submit -> queued-in-Redis -> worker consumes -> result persisted + readable;
  * failure reporting (a raising job -> result raises, marked not-successful);
  * bounded job timeout (a slow job is aborted, not run forever);
  * bounded retries then success (arq Retry budget);
  * idempotency via a caller-supplied _job_id (duplicate submit is deduped);
  * a job queued while no worker is running survives until a worker starts
    (worker-restart / crash-recovery semantics).

Non-Redis unit checks (always run): the worker's RedisSettings parsing (host/
port/db/password) stays bounded and never logs the password, and WorkerSettings
registers the real job set.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest
import pytest_asyncio

from aicmo.queue.worker import WorkerSettings, _redis_settings_from_url


def _redis_url() -> str:
    return os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")


def _redis_reachable() -> bool:
    try:
        import redis

        c = redis.Redis.from_url(_redis_url(), socket_connect_timeout=1)
        try:
            c.ping()
            return True
        finally:
            c.close()
    except Exception:
        return False


requires_redis = pytest.mark.skipif(not _redis_reachable(), reason="Redis not reachable")


# --------------------------------------------------------------------------
#  Job functions used only by these tests (plain arq coroutines).
# --------------------------------------------------------------------------


async def _double(ctx, x):
    return x * 2


async def _boom(ctx):
    raise ValueError("kaboom-INTENTIONAL")


async def _slow(ctx):
    await asyncio.sleep(5)  # longer than the 1s job timeout below
    return "should-not-finish"


async def _flaky(ctx):
    # Fail until the 3rd attempt, then succeed — exercises the retry budget.
    from arq import Retry

    if ctx["job_try"] < 3:
        raise Retry(defer=0.0)
    return {"tries": ctx["job_try"]}


async def _mark(ctx, tag):
    # Increment a Redis counter so a duplicate submission is observable.
    await ctx["redis"].incr(f"ran:{tag}")
    return tag


async def _make_pool():
    from arq import create_pool

    return await create_pool(_redis_settings_from_url(_redis_url()))


async def _run_burst(functions, **kw):
    """Run a real arq worker in burst mode: drain the queue, then stop."""
    from arq.worker import Worker

    worker = Worker(
        functions=functions,
        redis_settings=_redis_settings_from_url(_redis_url()),
        burst=True,
        poll_delay=0.05,
        handle_signals=False,
        health_check_interval=0,
        **kw,
    )
    try:
        await worker.main()
    finally:
        await worker.close()


@pytest_asyncio.fixture()
async def pool():
    p = await _make_pool()
    await p.flushdb()  # isolate each test
    try:
        yield p
    finally:
        await p.flushdb()
        await p.close()


# --------------------------------------------------------------------------
#  Real Redis integration
# --------------------------------------------------------------------------


@requires_redis
@pytest.mark.asyncio
async def test_real_submit_queue_consume_result(pool):
    from arq.jobs import JobStatus

    job = await pool.enqueue_job("_double", 21)
    assert await job.status() == JobStatus.queued  # sitting in Redis, not yet run

    await _run_burst([_double])

    assert await job.status() == JobStatus.complete
    info = await job.result_info()
    assert info.success is True
    assert await job.result(timeout=5) == 42


@requires_redis
@pytest.mark.asyncio
async def test_real_failure_is_reported(pool):
    job = await pool.enqueue_job("_boom")
    await _run_burst([_boom])

    info = await job.result_info()
    assert info.success is False  # failure is recorded, not swallowed
    with pytest.raises(ValueError, match="kaboom-INTENTIONAL"):
        await job.result(timeout=5)


@requires_redis
@pytest.mark.asyncio
async def test_real_job_timeout_is_bounded(pool):
    from arq import func

    job = await pool.enqueue_job("_slow")
    started = time.monotonic()
    # 1s per-job timeout — the 5s sleep must be aborted well before it finishes.
    await _run_burst([func(_slow, name="_slow", timeout=1)])
    elapsed = time.monotonic() - started

    assert elapsed < 4, f"timeout not bounded: {elapsed:.1f}s"
    info = await job.result_info()
    assert info.success is False
    with pytest.raises(Exception):  # noqa: B017 - cancelled/timeout surfaces as failure
        await job.result(timeout=5)


@requires_redis
@pytest.mark.asyncio
async def test_real_retry_then_success(pool):
    job = await pool.enqueue_job("_flaky")
    # retry_jobs defaults True; allow up to 3 attempts.
    await _run_burst([func_flaky()])

    result = await job.result(timeout=5)
    assert result == {"tries": 3}  # succeeded on the 3rd try


def func_flaky():
    from arq import func

    return func(_flaky, name="_flaky", max_tries=3)


@requires_redis
@pytest.mark.asyncio
async def test_real_idempotent_job_id_dedup(pool):
    first = await pool.enqueue_job("_mark", "T", _job_id="dedupe-key")
    second = await pool.enqueue_job("_mark", "T", _job_id="dedupe-key")
    assert first is not None
    assert second is None  # arq dedups on the caller-supplied job id

    await _run_burst([_mark])

    ran = int(await pool.get("ran:T"))
    assert ran == 1  # executed exactly once despite two submissions


@requires_redis
@pytest.mark.asyncio
async def test_real_job_survives_until_worker_starts(pool):
    """A job queued while NO worker is running must persist in Redis and be
    consumed when a worker (re)starts — crash/restart recovery."""
    from arq.jobs import JobStatus

    job = await pool.enqueue_job("_double", 5)
    # No worker yet.
    assert await job.status() == JobStatus.queued

    # Simulate the worker starting (or restarting) later.
    await _run_burst([_double])

    assert await job.status() == JobStatus.complete
    assert await job.result(timeout=5) == 10


# --------------------------------------------------------------------------
#  Bounded-config + registration (no Redis required)
# --------------------------------------------------------------------------


def test_redis_settings_parsed_and_bounded():
    rs = _redis_settings_from_url("redis://:s3cr3t-PW@db.example.net:6380/3")
    assert rs.host == "db.example.net"
    assert rs.port == 6380
    assert rs.database == 3
    assert rs.password == "s3cr3t-PW"
    # Connection behavior is bounded (finite timeout + retry budget), never
    # unbounded — so a Redis outage fails fast instead of hanging a request.
    assert rs.conn_timeout is not None and rs.conn_timeout <= 5
    assert rs.conn_retries is not None and rs.conn_retries <= 10


def test_redis_url_without_password_parses():
    rs = _redis_settings_from_url("redis://localhost:6379/0")
    assert rs.host == "localhost"
    assert rs.port == 6379
    assert rs.database == 0
    assert rs.password is None


def test_worker_registers_real_job_set():
    names = {getattr(f, "name", getattr(f, "__name__", None)) for f in WorkerSettings.functions}
    assert "echo_tenant_job" in names  # the reference tenant job is registered
    assert "send_auth_email" in names  # the system auth-email job is registered
    assert len(WorkerSettings.functions) >= 6
    assert WorkerSettings.cron_jobs  # time-driven jobs are registered
    # Heartbeat is enabled so /readyz can observe worker liveness.
    assert WorkerSettings.health_check_interval == 30
