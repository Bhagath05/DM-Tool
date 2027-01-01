"""P0-4F.17E.1 — queue recovery for orphaned QUEUED generation jobs (F-1).

Real Postgres; the ARQ transport is a controllable fake pool (no real/paid
provider calls, no worker execution). Skips when PG is unreachable. Covers:
enqueue exception / None / Redis-unavailable handling; sweeper discovery, lease,
backoff, max-age escalation, re-enqueue; lease concurrency; job already
running/terminal; ambiguous dispatch timeout; provider-operation guards
(submitted/unknown/succeeded block re-dispatch); cross-tenant isolation; RLS
maintenance context; and Redis recovery after an outage. Duplicate-delivery /
exactly-once-under-re-dispatch is covered by the 17C/17D atomic-claim + ledger
suites; here we prove the sweeper never double-leases and never re-dispatches a
job with an existing provider operation.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.generation import service as gen_service
from aicmo.modules.generation.models import (
    POP_SUBMITTED,
    POP_SUCCEEDED,
    POP_UNKNOWN,
    GenerationJob,
    ProviderOperation,
)
from aicmo.queue.enqueue import TENANT_KW
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


class _FakePool:
    """Captures enqueue calls; can succeed, return None, or raise."""

    def __init__(self, *, result: str = "ok", raises: Exception | None = None):
        self.calls: list = []
        self._result = result
        self._raises = raises

    async def enqueue_job(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        if self._raises is not None:
            raise self._raises
        return None if self._result is None else object()


async def _seed_tenant(org, brand, user, tag):
    async with SessionLocal() as s:
        await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                        {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"})
        await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                        {"i": org, "s": f"o{tag}", "n": "O", "o": user})
        await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                             "VALUES (:i,:o,:s,:n,:u)"),
                        {"i": brand, "o": org, "s": f"b{tag}", "n": "B", "u": user})
        await s.commit()


async def _seed_job(org, brand, user, *, status="queued", age_seconds=0, created_age_seconds=None):
    """Insert a job, then age its updated_at (lease clock) and created_at."""
    job = uuid.uuid4()
    created_age = created_age_seconds if created_age_seconds is not None else age_seconds
    async with SessionLocal() as s:
        await s.execute(
            text("INSERT INTO generation_jobs "
                 "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload) "
                 "VALUES (:i,:o,:b,:u,'content',:st,'{}'::jsonb)"),
            {"i": job, "o": org, "b": brand, "u": user, "st": status},
        )
        await s.execute(
            text("UPDATE generation_jobs SET updated_at = now() - make_interval(secs => :a), "
                 "created_at = now() - make_interval(secs => :c) WHERE id = :i"),
            {"a": age_seconds, "c": created_age, "i": job},
        )
        await s.commit()
    return job


async def _cleanup(org, user):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.commit()


@pytest_asyncio.fixture()
async def tenant():
    tag = uuid.uuid4().hex[:8]
    org, brand, user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _seed_tenant(org, brand, user, tag)
    yield {"org": org, "brand": brand, "user": user}
    await _cleanup(org, user)


def _tctx(t):
    return TenantContext(
        user_id=str(t["user"]), user_uuid=t["user"], organization_id=t["org"],
        brand_id=t["brand"], member_id=t["user"], role_slugs=frozenset(), permissions=frozenset(),
    )


async def _status(job):
    async with SessionLocal() as s:
        row = await s.get(GenerationJob, job)
        return row.status, row.error_category


_GRACE = gen_service.GENERATION_DISPATCH_GRACE_SECONDS
_MAXAGE = gen_service.GENERATION_DISPATCH_MAX_AGE_SECONDS


# ---------------------------------------------------------------------
#  safe_enqueue — exception / None / Redis-unavailable  (Tests 1,2,3,13)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_safe_enqueue_handles_exception_none_and_timeout(tenant):
    ctx = _tctx(tenant)
    job = uuid.uuid4()
    # Exception (generic), None (dedup/disabled), and an ambiguous timeout all → False.
    assert await gen_service.safe_enqueue(_FakePool(raises=RuntimeError("redis down")), job_id=job, tenant=ctx) is False
    assert await gen_service.safe_enqueue(_FakePool(result=None), job_id=job, tenant=ctx) is False
    assert await gen_service.safe_enqueue(_FakePool(raises=TimeoutError("read timeout")), job_id=job, tenant=ctx) is False
    # Success → True, and the deterministic _job_id is used (idempotent transport).
    pool = _FakePool()
    assert await gen_service.safe_enqueue(pool, job_id=job, tenant=ctx) is True
    assert pool.calls[0][2]["_job_id"] == f"gen:{job}"


# ---------------------------------------------------------------------
#  Sweeper discovery / re-enqueue / backoff  (Tests 4,5,6,7)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_sweeper_redispatches_orphaned_queued_job(tenant):
    """A job left QUEUED (crash after commit, before enqueue) is re-dispatched."""
    job = await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)
    pool = _FakePool()
    stats = await _run_recover(pool)
    assert stats["recovered"] == 1 and stats["leased"] == 1
    assert any(args[0] == str(job) for _fn, args, _kw in pool.calls)
    st, _ = await _status(job)
    assert st == "queued"  # still queued (no worker in this test); message re-sent


@requires_pg
@pytest.mark.asyncio
async def test_sweeper_respects_backoff(tenant):
    """A freshly-queued job (updated_at recent) is NOT a dispatch candidate."""
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=0)
    pool = _FakePool()
    stats = await _run_recover(pool)
    assert stats["candidates"] == 0 and pool.calls == []


# ---------------------------------------------------------------------
#  Max-age escalation + lease concurrency  (Tests 8,9)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_sweeper_escalates_past_max_age(tenant):
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"],
                    age_seconds=_GRACE + 60, created_age_seconds=_MAXAGE + 60)
    pool = _FakePool()
    stats = await _run_recover(pool)
    assert stats["escalated_failed"] == 1 and pool.calls == []


@requires_pg
@pytest.mark.asyncio
async def test_lease_prevents_double_dispatch(tenant):
    """A second sweep immediately after a lease does not re-dispatch (updated_at
    was bumped by the lease → no longer a candidate within the grace window)."""
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)
    p1 = _FakePool()
    s1 = await _run_recover(p1)
    p2 = _FakePool()
    s2 = await _run_recover(p2)
    assert s1["leased"] == 1 and s2["leased"] == 0 and p2.calls == []


# ---------------------------------------------------------------------
#  Job changed state before redispatch  (Tests 11,12)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_running_or_terminal_jobs_are_not_candidates(tenant):
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], status="running", age_seconds=_GRACE + 60)
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], status="completed", age_seconds=_GRACE + 60)
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], status="failed", age_seconds=_GRACE + 60)
    pool = _FakePool()
    stats = await _run_recover(pool)
    assert stats["candidates"] == 0 and pool.calls == []


# ---------------------------------------------------------------------
#  Provider-operation guards  (Tests 14,15,16)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("op_state", [POP_SUBMITTED, POP_UNKNOWN, POP_SUCCEEDED])
async def test_queued_job_with_provider_op_is_blocked_not_redispatched(tenant, op_state):
    job = await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)
    async with SessionLocal() as s:
        s.add(ProviderOperation(
            id=uuid.uuid4(), organization_id=tenant["org"], brand_id=tenant["brand"],
            generation_job_id=job, operation="llm", provider="openai", model="gpt-5.6",
            idempotency_key=f"k-{job}", state=op_state,
        ))
        await s.commit()
    pool = _FakePool()
    stats = await _run_recover(pool)
    assert stats["blocked_provider_op"] == 1 and pool.calls == []  # NEVER re-invokes the provider
    st, cat = await _status(job)
    assert st == "failed" and cat == "dispatch_blocked_provider_op"


# ---------------------------------------------------------------------
#  Cross-tenant isolation + RLS  (Tests 17,18)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_dispatch_carries_each_jobs_own_tenant(tenant):
    other_tag = uuid.uuid4().hex[:8]
    o2, b2, u2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _seed_tenant(o2, b2, u2, other_tag)
    try:
        j1 = await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)
        j2 = await _seed_job(o2, b2, u2, age_seconds=_GRACE + 60)
        pool = _FakePool()
        await _run_recover(pool)
        by_job = {args[0]: kw[TENANT_KW]["organization_id"] for _fn, args, kw in pool.calls}
        assert by_job[str(j1)] == str(tenant["org"])
        assert by_job[str(j2)] == str(o2)  # each job re-dispatched under its OWN tenant
    finally:
        await _cleanup(o2, u2)


@requires_pg
@pytest.mark.asyncio
async def test_sweeper_functions_under_rls_enabled(monkeypatch, tenant):
    from aicmo.db import rls as _rls

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)
    job = await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)
    pool = _FakePool()
    stats = await _run_recover(pool)
    assert stats["recovered"] == 1
    assert any(args[0] == str(job) for _fn, args, _kw in pool.calls)


# ---------------------------------------------------------------------
#  Redis recovery after a temporary outage  (Test 19)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_recovery_after_temporary_redis_outage(tenant):
    job = await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)
    # Outage: enqueue raises → not recovered, but the job stays QUEUED (lease bumped).
    s1 = await _run_recover(_FakePool(raises=ConnectionError("redis down")))
    assert s1["leased"] == 1 and s1["recovered"] == 0
    st, _ = await _status(job)
    assert st == "queued"
    # Age past the grace window again so it's re-leasable, then Redis is back.
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE generation_jobs SET updated_at = now() - make_interval(secs => :a) WHERE id = :i"),
            {"a": _GRACE + 60, "i": job},
        )
        await s.commit()
    pool = _FakePool()
    s2 = await _run_recover(pool)
    assert s2["recovered"] == 1 and any(args[0] == str(job) for _fn, args, _kw in pool.calls)


# ---------------------------------------------------------------------
#  Observability summary
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_queue_recovery_summary_counts(tenant):
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=_GRACE + 60)      # eligible
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"], age_seconds=0)                # waiting backoff
    await _seed_job(tenant["org"], tenant["brand"], tenant["user"],
                    age_seconds=_GRACE + 60, created_age_seconds=_MAXAGE + 60)                     # escalatable
    async with SessionLocal() as s:
        summ = await gen_service.queue_recovery_summary(s, organization_id=tenant["org"])
    assert summ["queued_total"] == 3
    assert summ["eligible_for_dispatch"] == 1
    assert summ["waiting_backoff"] == 1
    assert summ["escalatable"] == 1


# ---------------------------------------------------------------------
#  helper: run the sweeper in its own session
# ---------------------------------------------------------------------


async def _run_recover(pool) -> dict:
    async with SessionLocal() as s:
        return await gen_service.recover_orphaned_queued_jobs(s, pool=pool)
