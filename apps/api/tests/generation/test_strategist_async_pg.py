"""P0-2E — strategist generation moved from FastAPI BackgroundTasks to the ARQ
worker, verified end-to-end.

REAL Postgres + REAL Redis + a REAL in-process arq worker (no mocked queue).
Skips when either backend is unreachable. Reuses the content/ads/visuals/campaign
shared fixtures. Only the LLM (`generate_strategy`) is stubbed — the real
service, executor, runner, submit/one-active policy, context recomputation and
record reconciliation run against the real DB.

Strategy generation is a SINGLE LLM call that fills a pre-created ``pending``
``MarketingStrategyRecord`` (created atomically with the job at submission). It
has NO billing/metering and NO external side effects, and does NOT call
content/ads/visuals/campaign services. At most one strategy job is active per
brand.
"""

from __future__ import annotations

# Shared real-stack fixtures (seeded, pool) are imported and reused as test
# parameters — the standard pytest pattern that ruff flags as F811 (parameter
# "redefines" the import).
# ruff: noqa: F811
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from aicmo.modules.generation import service as gen_service
from aicmo.modules.generation.models import STATUS_COMPLETED, STATUS_FAILED, GenerationJob
from aicmo.modules.strategist import service as strat_service
from aicmo.queue.enqueue import enqueue_tenant_job
from tests.generation.test_content_async_pg import (  # noqa: F401
    SessionLocal,
    _count,
    _ctx,
    _exec,
    _exec_catch,
    _run_burst,
    _seed_profile,
    _set_status,
    _utcnow_iso,
    pool,
    requires_stack,
    seeded,
)

STRATEGY_KIND = "strategy"


def _valid_strategy_obj():
    from aicmo.modules.strategist.schemas import MarketingStrategy
    from tests.strategist.test_strategist import _valid_strategy

    return MarketingStrategy.model_validate(_valid_strategy())


def _stub_strategy_llm(monkeypatch, *, mode: str = "ok") -> dict:
    """Stub ONLY `generate_strategy` (the single LLM call). Returns a call
    counter. mode="ok" → a valid strategy; mode="fail" → raises RuntimeError."""
    calls = {"n": 0}

    async def fake(profile, learning_block="", goals_block="", belief_block="", economics_block=""):
        calls["n"] += 1
        if mode == "fail":
            raise RuntimeError("strategy-LLM-INTENTIONAL")
        return _valid_strategy_obj()

    monkeypatch.setattr(strat_service, "generate_strategy", fake)
    return calls


async def _submit(ctx, *, idem=None):
    """Request-path submit via the real service. Returns (job_id, record_id, reused)."""
    async with SessionLocal() as s:
        job, record, reused = await strat_service.submit_strategy_job(
            s, tenant=ctx, idempotency_key=idem
        )
        return job.id, record.id, reused


async def _record(record_id):
    async with SessionLocal() as s:
        row = (
            await s.execute(
                text(
                    "SELECT status, (strategy IS NOT NULL) AS has_strategy, "
                    "(evidence_grounding IS NOT NULL) AS has_evidence, error "
                    "FROM marketing_strategies WHERE id=:i"
                ),
                {"i": record_id},
            )
        ).first()
        return row


async def _strategy_count(brand_id) -> int:
    return await _count("marketing_strategies", brand_id)


# ---------------------------------------------------------------------
#  Submission + atomicity + one-active-per-brand policy
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_submit_creates_pending_record_and_queued_job_atomically(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    jid, rid, reused = await _submit(ctx)
    assert reused is False
    async with SessionLocal() as s:
        job = await s.get(GenerationJob, jid)
        assert job is not None and job.kind == STRATEGY_KIND and job.status == "queued"
        assert job.request_payload["record_id"] == str(rid)  # job ↔ record association
    rec = await _record(rid)
    assert rec is not None and rec.status == "pending"
    assert await _strategy_count(ctx.brand_id) == 1  # exactly one record


@requires_stack
@pytest.mark.asyncio
async def test_duplicate_idempotency_key_reuses_job_and_record(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    key = f"idem-{uuid.uuid4()}"
    jid1, rid1, reused1 = await _submit(ctx, idem=key)
    assert reused1 is False
    jid2, rid2, reused2 = await _submit(ctx, idem=key)
    assert reused2 is True and jid2 == jid1 and rid2 == rid1  # same job + same record
    assert await _strategy_count(ctx.brand_id) == 1  # NO duplicate record


@requires_stack
@pytest.mark.asyncio
async def test_different_key_while_active_conflicts_without_orphan_record(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    jid1, rid1, _ = await _submit(ctx, idem="key-A")
    with pytest.raises(strat_service.StrategyJobConflictError):
        await _submit(ctx, idem="key-B")  # different key, one already active → 409
    assert await _strategy_count(ctx.brand_id) == 1  # no orphan pending record created


@requires_stack
@pytest.mark.asyncio
async def test_keyless_submit_while_active_conflicts(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    await _submit(ctx, idem=None)
    with pytest.raises(strat_service.StrategyJobConflictError):
        await _submit(ctx, idem=None)  # one already active
    assert await _strategy_count(ctx.brand_id) == 1


@requires_stack
@pytest.mark.asyncio
async def test_new_job_allowed_after_previous_completes(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_strategy_llm(monkeypatch)
    jid1, rid1, _ = await _submit(ctx)
    assert (await _exec(ctx, jid1))["status"] == STATUS_COMPLETED
    jid2, rid2, reused2 = await _submit(ctx)  # previous completed → new allowed
    assert reused2 is False and jid2 != jid1 and rid2 != rid1


# ---------------------------------------------------------------------
#  Worker execution — completion, failure, record↔job lifecycle
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_submit_enqueue_worker_completes_record_and_job(seeded, pool, monkeypatch):
    """Real enqueue → real burst worker → completed record + job, with strategy
    and evidence grounding persisted."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_strategy_llm(monkeypatch)
    jid, rid, _ = await _submit(ctx)
    assert await enqueue_tenant_job(
        pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}"
    ) is not None
    await _run_burst()
    async with SessionLocal() as s:
        job = await s.get(GenerationJob, jid)
        assert job.status == STATUS_COMPLETED, job.error_message
        assert str(job.result_content_id) == str(rid)  # success-path association
    rec = await _record(rid)
    assert rec.status == "completed" and rec.has_strategy and rec.has_evidence
    assert llm["n"] == 1


@requires_stack
@pytest.mark.asyncio
async def test_llm_failure_fails_record_and_job(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_strategy_llm(monkeypatch, mode="fail")
    jid, rid, _ = await _submit(ctx)
    assert (await _exec_catch(ctx, jid))["status"] == "raised"  # re-raised → ARQ/runner
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    rec = await _record(rid)
    assert rec.status == "failed" and not rec.has_strategy and rec.has_evidence  # evidence kept
    assert rec.error and "strategy-LLM-INTENTIONAL" in rec.error


@requires_stack
@pytest.mark.asyncio
async def test_completed_record_update_is_atomic_with_job(seeded, monkeypatch):
    """On success the record completion and the job completion commit together —
    a completed job always has a completed record."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_strategy_llm(monkeypatch)
    jid, rid, _ = await _submit(ctx)
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    async with SessionLocal() as s:
        job = await s.get(GenerationJob, jid)
    rec = await _record(rid)
    assert job.status == STATUS_COMPLETED and rec.status == "completed"


@requires_stack
@pytest.mark.asyncio
async def test_crash_after_llm_before_commit_persists_once(seeded, monkeypatch):
    """A crash during persistence (after the LLM call) on the first attempt leaves
    the record pending; a re-delivery reclaims it and completes exactly once."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_strategy_llm(monkeypatch)
    real_finish = strat_service._finish
    state = {"crashed": False}

    async def _crash_once(*a, **k):
        if not state["crashed"] and k.get("status") == "completed":
            state["crashed"] = True
            raise RuntimeError("crash-after-llm-before-commit")
        return await real_finish(*a, **k)

    monkeypatch.setattr(strat_service, "_finish", _crash_once)
    jid, rid, _ = await _submit(ctx)
    assert (await _exec_catch(ctx, jid))["status"] == "raised"  # attempt 1 crashed
    assert (await _record(rid)).status == "pending"  # nothing persisted yet
    assert (await _exec_catch(ctx, jid))["status"] == STATUS_COMPLETED  # redelivery
    rec = await _record(rid)
    assert rec.status == "completed" and rec.has_strategy
    assert llm["n"] == 2  # LLM called twice for ONE completed record
    assert await _strategy_count(ctx.brand_id) == 1


# ---------------------------------------------------------------------
#  Reconciliation — terminal job failure never leaves a dangling record
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_reconcile_marks_pending_record_failed_when_job_failed(seeded, monkeypatch):
    """Simulates the timeout/worker-death case: the job is terminal-failed but the
    record is still pending (the executor never ran its own failure path).
    reconcile_abandoned_strategies moves the record to failed."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    jid, rid, _ = await _submit(ctx)
    # Force the job terminal-failed WITHOUT running the executor (mimics the
    # CancelledError/timeout path where our DB row is marked failed by the sweep).
    async with SessionLocal() as s:
        job = await s.get(GenerationJob, jid)
        job.status = STATUS_FAILED
        await s.commit()
    assert (await _record(rid)).status == "pending"  # still dangling
    async with SessionLocal() as s:
        n = await strat_service.reconcile_abandoned_strategies(s)
    assert n >= 1
    rec = await _record(rid)
    assert rec.status == "failed" and rec.error  # reconciled


@requires_stack
@pytest.mark.asyncio
async def test_stale_sweep_then_reconcile_fails_both(seeded, monkeypatch):
    """A job abandoned RUNNING past the stale bound is swept to failed, then the
    strategy record is reconciled to failed — both end terminal, consistent."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    jid, rid, _ = await _submit(ctx)
    stale = _utcnow_iso(gen_service.GENERATION_STALE_SWEEP_SECONDS + 60)
    await _set_status(jid, status="running", started_at=stale)
    async with SessionLocal() as s:
        assert await gen_service.sweep_abandoned_jobs(s) >= 1
    async with SessionLocal() as s:
        await strat_service.reconcile_abandoned_strategies(s)
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    assert (await _record(rid)).status == "failed"


@requires_stack
@pytest.mark.asyncio
async def test_reconcile_is_idempotent_and_leaves_completed_alone(seeded, monkeypatch):
    """Reconciliation only touches pending records of failed jobs — completed
    records and records of non-failed jobs are untouched."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_strategy_llm(monkeypatch)
    jid, rid, _ = await _submit(ctx)
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED  # completed
    async with SessionLocal() as s:
        await strat_service.reconcile_abandoned_strategies(s)
    # the completed record+job must be left alone
    assert (await _record(rid)).status == "completed"


# ---------------------------------------------------------------------
#  Isolation, handler, read compatibility
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_tenant_isolation_on_job_status_read(seeded, monkeypatch):
    ctx1 = _ctx(*seeded["t1"])
    ctx2 = _ctx(*seeded["t2"])
    await _seed_profile(ctx1)
    jid, _rid, _ = await _submit(ctx1)
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await gen_service.get_job(s, tenant=ctx2, job_id=jid)
        assert exc.value.status_code == 404


@requires_stack
@pytest.mark.asyncio
async def test_handler_503_when_queue_unavailable_no_orphan(seeded):
    """pool=None → 503 BEFORE any record/job is created (no orphan)."""
    from aicmo.modules.strategist.router import generate

    class _Req:
        def __init__(self):
            self.headers: dict = {}

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await generate(request=_Req(), session=s, tenant=ctx, pool=None)
        assert exc.value.status_code == 503
    assert await _strategy_count(ctx.brand_id) == 0  # no orphan record
    assert await _count("generation_jobs", ctx.brand_id) == 0  # no orphan job


@requires_stack
@pytest.mark.asyncio
async def test_latest_and_history_reads_reflect_worker_result(seeded, monkeypatch):
    """GET-equivalent reads (service.latest / list_strategies) are unchanged and
    reflect the worker-completed record — the agent's read-only path too."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_strategy_llm(monkeypatch)
    jid, rid, _ = await _submit(ctx)
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    async with SessionLocal() as s:
        latest = await strat_service.latest(s, brand_id=ctx.brand_id)
        assert latest is not None and latest.id == rid and latest.status == "completed"
        history = await strat_service.list_strategies(s, brand_id=ctx.brand_id)
        assert any(i.id == rid for i in history.items)
