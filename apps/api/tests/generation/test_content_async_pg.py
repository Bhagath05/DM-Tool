"""P0-2A — content generation moved to the ARQ worker, verified end-to-end.

REAL Postgres (source of truth) + REAL Redis/ARQ (transport) + a REAL in-process
arq worker. No mocked queue. Skips cleanly when either backend is unreachable —
point TEST_DATABASE_URL + TEST_REDIS_URL at disposable instances to run it.

Proves, on real infrastructure:
  * submit -> queued in Postgres AND Redis -> worker consumes -> completed with a
    persisted result pointer (generic runner, exercised via a test executor);
  * idempotency: a duplicate submit (same key) reuses the live job and executes
    exactly once (no duplicate generation/charge);
  * failure reporting: a raising executor marks the job failed with a bounded
    message and persists NO partial work;
  * crash/restart recovery: a job queued while no worker runs is consumed when a
    worker (re)starts;
  * missing-executor safety; tenant isolation on job-status reads (404 cross-tenant);
  * the HTTP handler contract: 202 + job id, explicit 503 when Redis is down
    (never a synchronous/in-process fallback), validate-before-enqueue, and
    idempotency-key dedup;
  * the REAL content executor persists a GeneratedContent row (LLM stubbed).
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.generation import service as gen_service
from aicmo.modules.generation.models import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    GenerationJob,
)
from aicmo.modules.generation.service import GenerationResult, register_executor
from aicmo.queue.enqueue import enqueue_tenant_job
from aicmo.queue.worker import _redis_settings_from_url
from aicmo.tenancy.context import TenantContext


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


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_stack = pytest.mark.skipif(
    not (_redis_reachable() and _pg_reachable()),
    reason="needs real Redis + Postgres (TEST_REDIS_URL / TEST_DATABASE_URL)",
)

# ---------------------------------------------------------------------
#  Test executors (register once at import). Keyed on test-only kinds.
# ---------------------------------------------------------------------

_RUNS: dict[str, int] = {}


async def _echo_exec(session, tenant, payload) -> GenerationResult:
    _RUNS["echo"] = _RUNS.get("echo", 0) + 1
    return GenerationResult(content_id=uuid.UUID(payload["content_id"]), summary={"ok": True})


async def _boom_exec(session, tenant, payload) -> GenerationResult:
    _RUNS["boom"] = _RUNS.get("boom", 0) + 1
    raise ValueError("boom-INTENTIONAL")


register_executor("test_echo", _echo_exec)
register_executor("test_boom", _boom_exec)


def _ctx(org, brand, user, member=None) -> TenantContext:
    return TenantContext(
        user_id=str(user),
        user_uuid=user,
        organization_id=org,
        brand_id=brand,
        member_id=member or uuid.uuid4(),
        role_slugs=frozenset({"owner"}),
        permissions=frozenset({"content.create"}),
    )


async def _seed_tenant(session, *, org, brand, user, tag) -> None:
    await session.execute(
        text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
        {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"},
    )
    await session.execute(
        text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
        {"i": org, "s": f"o{tag}", "n": "O", "o": user},
    )
    await session.execute(
        text(
            "INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
            "VALUES (:i,:o,:s,:n,:u)"
        ),
        {"i": brand, "o": org, "s": f"b{tag}", "n": "B", "u": user},
    )
    await session.commit()


@pytest_asyncio.fixture()
async def seeded():
    """Two isolated tenants; cleaned up afterwards."""
    tag = uuid.uuid4().hex[:8]
    t1 = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())  # org, brand, user
    t2 = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    async with SessionLocal() as s:
        await _seed_tenant(s, org=t1[0], brand=t1[1], user=t1[2], tag=f"{tag}a")
        await _seed_tenant(s, org=t2[0], brand=t2[1], user=t2[2], tag=f"{tag}b")
    yield {"t1": t1, "t2": t2}
    async with SessionLocal() as s:
        for org, _brand, user in (t1, t2):
            await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
            await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.commit()


@pytest_asyncio.fixture()
async def pool():
    from arq import create_pool

    p = await create_pool(_redis_settings_from_url(_redis_url()))
    await p.flushdb()
    try:
        yield p
    finally:
        await p.flushdb()
        await p.close()


async def _run_burst() -> None:
    from arq import func
    from arq.worker import Worker

    from aicmo.modules.generation.tasks import run_generation_job

    w = Worker(
        functions=[func(run_generation_job, name="run_generation_job", timeout=30, max_tries=2)],
        redis_settings=_redis_settings_from_url(_redis_url()),
        burst=True,
        poll_delay=0.05,
        handle_signals=False,
        health_check_interval=0,
    )
    await w.main()
    await w.close()


async def _create_job(ctx, *, kind, payload, idem=None):
    async with SessionLocal() as s:
        job, reused = await gen_service.create_job(
            s, tenant=ctx, kind=kind, request_payload=payload, idempotency_key=idem
        )
        await s.commit()
        return job.id, reused


# ---------------------------------------------------------------------
#  Generic runner — real enqueue -> worker -> persisted result
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_enqueue_worker_persisted_result(seeded, pool):
    _RUNS.clear()
    ctx = _ctx(*seeded["t1"])
    target = uuid.uuid4()
    jid, _ = await _create_job(ctx, kind="test_echo", payload={"content_id": str(target)})

    enq = await enqueue_tenant_job(
        pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}"
    )
    assert enq is not None
    async with SessionLocal() as s:  # queued in Postgres (source of truth)
        assert (await s.get(GenerationJob, jid)).status == STATUS_QUEUED
    assert await pool.zcard("arq:queue") == 1  # and queued in Redis (transport)

    await _run_burst()

    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED
        assert j.result_content_id == target
        assert j.started_at is not None and j.finished_at is not None
        assert j.attempt_count == 1
    assert _RUNS["echo"] == 1


@requires_stack
@pytest.mark.asyncio
async def test_duplicate_submit_runs_exactly_once(seeded, pool):
    _RUNS.clear()
    ctx = _ctx(*seeded["t1"])
    key = f"idem-{uuid.uuid4().hex}"
    target = uuid.uuid4()
    jid1, reused1 = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(target)}, idem=key
    )
    jid2, reused2 = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(target)}, idem=key
    )
    assert reused1 is False and reused2 is True
    assert jid1 == jid2  # the duplicate reused the live job

    await enqueue_tenant_job(
        pool, "run_generation_job", str(jid1), tenant=ctx, _job_id=f"gen:{jid1}"
    )
    await _run_burst()

    assert _RUNS["echo"] == 1  # exactly one execution despite two submits
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid1)).status == STATUS_COMPLETED


@requires_stack
@pytest.mark.asyncio
async def test_failure_is_reported_and_no_partial(seeded, pool):
    _RUNS.clear()
    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="test_boom", payload={})
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()

    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "ValueError"
        assert "boom-INTENTIONAL" in (j.error_message or "")
        assert j.result_content_id is None
    # bounded retries ran (max_tries=2) — the executor was attempted, not infinite
    assert _RUNS["boom"] >= 1


@requires_stack
@pytest.mark.asyncio
async def test_job_survives_until_worker_starts(seeded, pool):
    _RUNS.clear()
    ctx = _ctx(*seeded["t1"])
    target = uuid.uuid4()
    jid, _ = await _create_job(ctx, kind="test_echo", payload={"content_id": str(target)})
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    # No worker yet — the job waits in Redis + stays 'queued' in Postgres.
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_QUEUED
    await _run_burst()  # worker (re)starts later
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_COMPLETED


@requires_stack
@pytest.mark.asyncio
async def test_missing_executor_fails_closed(seeded, pool):
    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="no_such_kind", payload={})
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "no_executor"


@requires_stack
@pytest.mark.asyncio
async def test_tenant_isolation_on_status_read(seeded):
    from fastapi import HTTPException

    ctx1 = _ctx(*seeded["t1"])
    ctx2 = _ctx(*seeded["t2"])
    jid, _ = await _create_job(ctx1, kind="test_echo", payload={"content_id": str(uuid.uuid4())})
    async with SessionLocal() as s:
        # Owner can read.
        got = await gen_service.get_job(s, tenant=ctx1, job_id=jid)
        assert got.id == jid
        # Another tenant gets 404 (IDOR-safe), not another tenant's job.
        with pytest.raises(HTTPException) as exc:
            await gen_service.get_job(s, tenant=ctx2, job_id=jid)
        assert exc.value.status_code == 404


# ---------------------------------------------------------------------
#  HTTP handler contract (direct call — RBAC gate tested separately)
# ---------------------------------------------------------------------


class _FakeRequest:
    def __init__(self, headers=None):
        self.headers = headers or {}


class _FakePool:
    def __init__(self):
        self.calls = []

    async def enqueue_job(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        return object()


@requires_stack
@pytest.mark.asyncio
async def test_handler_returns_503_when_redis_down(seeded):
    from fastapi import HTTPException

    from aicmo.modules.content.router import generate_content
    from aicmo.modules.content.schemas import GenerateRequest

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    payload = GenerateRequest(content_type="social_post", platform="instagram", goal="more leads")
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await generate_content(
                payload=payload, request=_FakeRequest(), session=s, tenant=ctx, pool=None
            )
        assert exc.value.status_code == 503


@requires_stack
@pytest.mark.asyncio
async def test_handler_202_enqueues_and_idempotency_header(seeded):
    from aicmo.modules.content.router import generate_content
    from aicmo.modules.content.schemas import GenerateRequest

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    payload = GenerateRequest(content_type="social_post", platform="instagram", goal="more leads")
    pool = _FakePool()
    key = f"hdr-{uuid.uuid4().hex}"
    async with SessionLocal() as s:
        r1 = await generate_content(
            payload=payload,
            request=_FakeRequest({"X-Idempotency-Key": key}),
            session=s,
            tenant=ctx,
            pool=pool,
        )
        assert r1.status == STATUS_QUEUED
        r2 = await generate_content(
            payload=payload,
            request=_FakeRequest({"X-Idempotency-Key": key}),
            session=s,
            tenant=ctx,
            pool=pool,
        )
        assert r2.id == r1.id  # same key -> same job (no duplicate)
    assert len(pool.calls) == 1  # enqueued exactly once


@requires_stack
@pytest.mark.asyncio
async def test_handler_validates_before_enqueue(seeded):
    """A missing business profile -> 409 and NO job row (fail fast, never a
    queued job that can't succeed)."""
    from fastapi import HTTPException

    from aicmo.modules.content.router import generate_content
    from aicmo.modules.content.schemas import GenerateRequest

    ctx = _ctx(*seeded["t2"])  # t2 has NO business profile
    payload = GenerateRequest(content_type="social_post", platform="instagram", goal="more leads")
    pool = _FakePool()
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await generate_content(
                payload=payload, request=_FakeRequest(), session=s, tenant=ctx, pool=pool
            )
        assert exc.value.status_code == 409
    assert pool.calls == []
    async with SessionLocal() as s:
        from sqlalchemy import func, select

        n = await s.scalar(
            select(func.count())
            .select_from(GenerationJob)
            .where(GenerationJob.brand_id == ctx.brand_id)
        )
        assert n == 0


# ---------------------------------------------------------------------
#  Real content executor (LLM stubbed) -> persisted GeneratedContent
# ---------------------------------------------------------------------


async def _seed_profile(ctx) -> None:
    async with SessionLocal() as s:
        exists = await s.scalar(
            text("SELECT count(*) FROM business_profiles WHERE brand_id = :b"),
            {"b": ctx.brand_id},
        )
        if exists:
            return
        await s.execute(
            text(
                "INSERT INTO business_profiles "
                "(id, user_id, organization_id, brand_id, business_name, industry, "
                " target_audience, brand_tone, preferred_platforms, goals) "
                "VALUES (:i,:u,:o,:b,'Acme','retail',"
                "        'Small business owners who want growth','friendly', "
                "        '[\"instagram\"]'::jsonb, '[\"more leads\"]'::jsonb)"
            ),
            {
                "i": uuid.uuid4(),
                "u": str(ctx.user_uuid),
                "o": ctx.organization_id,
                "b": ctx.brand_id,
            },
        )
        await s.commit()


@requires_stack
@pytest.mark.asyncio
async def test_real_content_executor_persists_content(seeded, pool, monkeypatch):
    """End-to-end with the REAL content executor: stub only the LLM; a worker run
    produces a persisted GeneratedContent row and completes the job."""
    from aicmo.modules.content import service as content_service
    from aicmo.modules.content.schemas import ContentStrategy

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)

    fake_strategy = ContentStrategy(
        trend_influence="none — grounded in profile only",
        audience_angle="SMB owners seeking growth",
        strategy_note="lead with a clear, concrete benefit",
    )

    async def _fake_generate_content(**kwargs):
        return fake_strategy, {"caption": "Buy now"}, 10, 20

    # Stub the LLM at the single call site (service imported the symbol).
    monkeypatch.setattr(content_service, "generate_content", _fake_generate_content)
    # Keep billing side effects out of the e2e (covered by billing tests); the
    # generation MECHANISM + content persistence is what this verifies.
    from aicmo.modules.billing import billing_live

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(billing_live, "record_metered", _noop)

    payload = {"content_type": "social_post", "platform": "instagram", "goal": "more leads"}
    jid, _ = await _create_job(ctx, kind="content", payload=payload)
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()

    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED, j.error_message
        assert j.result_content_id is not None
        row = await s.execute(
            text("SELECT brand_id, content_type, platform FROM generated_content WHERE id = :i"),
            {"i": j.result_content_id},
        )
        got = row.first()
        assert got is not None
        assert got.brand_id == ctx.brand_id
        assert got.content_type == "social_post"


# =====================================================================
#  P0-2A.1 — idempotency lifecycle, exactly-once EFFECTS + real billing,
#  stale-job reclaim, concurrency defense.
# =====================================================================

_CONTENT_PAYLOAD = {
    "content_type": "social_post",
    "platform": "instagram",
    "goal": "more leads",
}


def _stub_content_llm(monkeypatch, *, fail_first: int = 0):
    """Stub ONLY the LLM provider call. record_metered runs for REAL so billing
    is exercised against the DB. `fail_first` makes the first N calls raise."""
    from aicmo.modules.content import service as content_service
    from aicmo.modules.content.schemas import ContentStrategy

    strategy = ContentStrategy(
        trend_influence="none — grounded in profile only",
        audience_angle="SMB owners seeking growth",
        strategy_note="lead with a clear, concrete benefit",
    )
    calls = {"n": 0}

    async def _fake(**kwargs):
        calls["n"] += 1
        if calls["n"] <= fail_first:
            raise RuntimeError("provider-INTENTIONAL-failure")
        return strategy, {"caption": "Buy now"}, 10, 20

    monkeypatch.setattr(content_service, "generate_content", _fake)
    return calls


async def _count(table: str, brand_id) -> int:
    async with SessionLocal() as s:
        return int(
            await s.scalar(
                text(f"SELECT count(*) FROM {table} WHERE brand_id = :b"), {"b": brand_id}
            )
        )


async def _exec(ctx, jid):
    async with SessionLocal() as s:
        return await gen_service.execute_job(s, tenant=ctx, job_id=jid)


async def _exec_catch(ctx, jid):
    """execute_job, catching an executor failure the way @tenant_job does (so
    the exception never re-raises through the session context manager). Returns
    the job runner's result dict, or {'status': 'raised'} on failure."""
    async with SessionLocal() as s:
        try:
            return await gen_service.execute_job(s, tenant=ctx, job_id=jid)
        except Exception:
            try:
                await s.rollback()
            except Exception:
                pass
            return {"status": "raised"}


async def _set_status(jid, *, status, started_at=None):
    async with SessionLocal() as s:
        await s.execute(
            text(
                "UPDATE generation_jobs SET status=:st, started_at=:sa, "
                "result_content_id=NULL WHERE id=:i"
            ),
            {"st": status, "sa": started_at, "i": jid},
        )
        await s.commit()


# ---- Idempotency lifecycle: dedup only while ACTIVE (queued/running) ----


@requires_stack
@pytest.mark.asyncio
async def test_idem_reuses_while_queued_and_running(seeded):
    ctx = _ctx(*seeded["t1"])
    key = f"k-{uuid.uuid4().hex}"
    jid, reused = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    assert reused is False
    # queued → reuse
    _, r2 = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    assert r2 is True
    # running → reuse (partial index covers queued+running)
    await _set_status(jid, status="running", started_at=_utcnow_iso())
    _, r3 = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    assert r3 is True


@requires_stack
@pytest.mark.asyncio
async def test_idem_new_job_after_completed(seeded):
    ctx = _ctx(*seeded["t1"])
    key = f"k-{uuid.uuid4().hex}"
    jid, _ = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    await _set_status(jid, status="completed")
    # A completed job no longer blocks the key — a resubmit is a NEW generation.
    jid2, reused = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    assert reused is False and jid2 != jid


@requires_stack
@pytest.mark.asyncio
async def test_idem_new_job_after_failed(seeded):
    ctx = _ctx(*seeded["t1"])
    key = f"k-{uuid.uuid4().hex}"
    jid, _ = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    await _set_status(jid, status="failed")
    jid2, reused = await _create_job(
        ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())}, idem=key
    )
    assert reused is False and jid2 != jid


# ---- Exactly-once EFFECTS: content + billing, under retries ----


@requires_stack
@pytest.mark.asyncio
async def test_completed_job_records_exactly_one_content_and_charge(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_content_llm(monkeypatch)
    jid, _ = await _create_job(ctx, kind="content", payload=_CONTENT_PAYLOAD)
    res = await _exec(ctx, jid)
    assert res["status"] == STATUS_COMPLETED
    assert await _count("generated_content", ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1  # real record_metered


@requires_stack
@pytest.mark.asyncio
async def test_retry_after_complete_no_duplicate_content_or_billing(seeded, monkeypatch):
    """A redelivery of an already-completed job (ARQ at-least-once) must not
    create a second GeneratedContent or a second usage_event."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_content_llm(monkeypatch)
    jid, _ = await _create_job(ctx, kind="content", payload=_CONTENT_PAYLOAD)
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    # Redeliver the SAME job → short-circuit.
    again = await _exec(ctx, jid)
    assert again["status"] == "already_completed"
    assert await _count("generated_content", ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1


@requires_stack
@pytest.mark.asyncio
async def test_failed_job_records_no_content_and_no_charge(seeded, pool, monkeypatch):
    """Provider fails every attempt → the whole generation transaction rolls
    back: no asset, no charge. Run through the real worker (ARQ retries)."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_content_llm(monkeypatch, fail_first=99)
    jid, _ = await _create_job(ctx, kind="content", payload=_CONTENT_PAYLOAD)
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    assert await _count("generated_content", ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0


@requires_stack
@pytest.mark.asyncio
async def test_retry_after_failure_generates_once(seeded, monkeypatch):
    """Attempt 1 fails (job → failed, nothing persisted); the retry reclaims the
    failed job (status != running) and succeeds → exactly one asset + one charge
    total, never two. Driven deterministically via direct re-delivery."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_content_llm(monkeypatch, fail_first=1)
    jid, _ = await _create_job(ctx, kind="content", payload=_CONTENT_PAYLOAD)

    r1 = await _exec_catch(ctx, jid)  # attempt 1 → provider fails
    assert r1["status"] == "raised"
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    assert await _count("generated_content", ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0

    r2 = await _exec_catch(ctx, jid)  # retry reclaims the failed job → succeeds
    assert r2["status"] == STATUS_COMPLETED
    assert await _count("generated_content", ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1


# ---- Stale-job reclaim + concurrency defense (the atomic claim) ----


@requires_stack
@pytest.mark.asyncio
async def test_stale_running_job_is_reclaimed(seeded):
    """A RUNNING row abandoned past the job timeout is reclaimed and completed."""
    _RUNS.clear()
    ctx = _ctx(*seeded["t1"])
    target = uuid.uuid4()
    jid, _ = await _create_job(ctx, kind="test_echo", payload={"content_id": str(target)})
    stale = _utcnow_iso(gen_service.GENERATION_JOB_TIMEOUT_SECONDS + 60)
    await _set_status(jid, status="running", started_at=stale)
    res = await _exec(ctx, jid)
    assert res["status"] == STATUS_COMPLETED
    assert _RUNS.get("echo") == 1
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).result_content_id == target


@requires_stack
@pytest.mark.asyncio
async def test_fresh_running_job_is_not_double_run(seeded):
    """A FRESH running row (another worker owns it) is NOT re-executed — the
    atomic claim loses, so no duplicate asset/charge can be produced."""
    _RUNS.clear()
    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())})
    await _set_status(jid, status="running", started_at=_utcnow_iso())  # fresh
    res = await _exec(ctx, jid)
    assert res["status"] == "skipped_in_progress"
    assert _RUNS.get("echo", 0) == 0  # executor NOT called


def _utcnow_iso(age_seconds: int = 0) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()


# ---- Stale-job SWEEPER (worker-death recovery when no worker restarts) ----

_SWEEP = None  # resolved lazily to gen_service.GENERATION_STALE_SWEEP_SECONDS


def _sweep_age(extra: int = 60) -> str:
    return _utcnow_iso(gen_service.GENERATION_STALE_SWEEP_SECONDS + extra)


async def _run_sweep() -> int:
    async with SessionLocal() as s:
        return await gen_service.sweep_abandoned_jobs(s)


@requires_stack
@pytest.mark.asyncio
async def test_sweep_fails_abandoned_running_job(seeded):
    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())})
    await _set_status(jid, status="running", started_at=_sweep_age())
    assert await _run_sweep() >= 1
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "abandoned"
        assert j.error_message and "abandoned" in j.error_message  # bounded, non-sensitive
        assert j.finished_at is not None


@requires_stack
@pytest.mark.asyncio
async def test_sweep_ignores_active_running_job(seeded):
    """A fresh/active RUNNING job (another worker executing it) is never swept."""
    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="test_echo", payload={"content_id": str(uuid.uuid4())})
    await _set_status(jid, status="running", started_at=_utcnow_iso(30))  # fresh
    await _run_sweep()
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_RUNNING


@requires_stack
@pytest.mark.asyncio
async def test_sweep_ignores_completed_queued_failed(seeded):
    """The sweeper only ever touches RUNNING rows — never completed/queued/failed."""
    ctx = _ctx(*seeded["t1"])
    jc, _ = await _create_job(ctx, kind="test_echo", payload={})
    jq, _ = await _create_job(ctx, kind="test_echo", payload={})
    jf, _ = await _create_job(ctx, kind="test_echo", payload={})
    await _set_status(jc, status="completed", started_at=_sweep_age())
    await _set_status(jf, status="failed", started_at=_sweep_age())
    # jq stays queued.
    await _run_sweep()
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jc)).status == STATUS_COMPLETED
        assert (await s.get(GenerationJob, jq)).status == STATUS_QUEUED
        assert (await s.get(GenerationJob, jf)).status == STATUS_FAILED


@requires_stack
@pytest.mark.asyncio
async def test_sweep_is_idempotent_across_repeated_runs(seeded):
    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="test_echo", payload={})
    await _set_status(jid, status="running", started_at=_sweep_age())
    assert await _run_sweep() >= 1
    async with SessionLocal() as s:
        finished1 = (await s.get(GenerationJob, jid)).finished_at
    await _run_sweep()  # second sweep must not re-touch the now-failed job
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.finished_at == finished1  # unchanged — not re-swept


@requires_stack
@pytest.mark.asyncio
async def test_swept_job_reclaimed_by_worker_runs_once(seeded, monkeypatch):
    """Sweep marks an abandoned job failed; a worker that returns later reclaims
    it and completes exactly once — no duplicate asset or charge."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_content_llm(monkeypatch)
    jid, _ = await _create_job(ctx, kind="content", payload=_CONTENT_PAYLOAD)
    await _set_status(jid, status="running", started_at=_sweep_age())
    assert await _run_sweep() >= 1
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    res = await _exec(ctx, jid)  # worker comes back → reclaims the failed job
    assert res["status"] == STATUS_COMPLETED
    assert await _count("generated_content", ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1


@requires_stack
@pytest.mark.asyncio
async def test_concurrent_sweep_and_reclaim_no_duplicate(seeded, monkeypatch):
    """Race the sweeper and a worker reclaim on the SAME abandoned job. The row
    lock serializes them: at most one asset + one charge, job ends terminal."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_content_llm(monkeypatch)
    jid, _ = await _create_job(ctx, kind="content", payload=_CONTENT_PAYLOAD)
    await _set_status(jid, status="running", started_at=_sweep_age())
    await asyncio.gather(_run_sweep(), _exec(ctx, jid), return_exceptions=True)
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status in (STATUS_COMPLETED, STATUS_FAILED)
    assert await _count("generated_content", ctx.brand_id) <= 1  # never duplicated
    assert await _count("usage_event", ctx.brand_id) <= 1


@requires_stack
@pytest.mark.asyncio
async def test_monitor_cron_invokes_the_sweeper(seeded):
    """The sweep is wired into the existing every-minute monitor_system_cron
    (CRON_JOBS) — running the cron fails an abandoned job."""
    from aicmo.observability.health import monitor_system_cron

    ctx = _ctx(*seeded["t1"])
    jid, _ = await _create_job(ctx, kind="test_echo", payload={})
    await _set_status(jid, status="running", started_at=_sweep_age())
    report = await monitor_system_cron({})
    assert "generation_abandoned_swept" in report  # the cron ran the sweep
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
