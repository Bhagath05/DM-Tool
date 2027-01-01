"""P0-4F.17E.3 — atomic quota reservation (resolves F-4).

Real Postgres, including GENUINE concurrent transactions (separate sessions /
connections) competing for the advisory-locked quota — not mocked concurrency.
Proves the invariant ``committed_usage + active_reservations <= limit`` holds
under contention, plus the reservation lifecycle, fail-closed behaviour, enforce-
off compatibility, and tenant isolation. No paid provider calls. Skips when PG is
unreachable.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select, text

from aicmo.config import get_settings
from aicmo.db.session import SessionLocal
from aicmo.modules.billing import plan_service
from aicmo.modules.billing import reservation as rsv
from aicmo.modules.billing.models import (
    QR_ACTIVE,
    QR_RECONCILIATION_REQUIRED,
    QuotaReservation,
    UsageEvent,
)
from aicmo.modules.generation.models import ProviderOperation
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


def _enable_enforcement(monkeypatch):
    monkeypatch.setenv("BILLING_ENFORCE_LIMITS", "true")
    get_settings.cache_clear()
    assert get_settings().billing_enforce_limits is True


async def _seed(org, brand, user, tag, *, limit):
    plan_slug = f"tp{tag}"
    now = datetime.now(UTC)
    async with SessionLocal() as s:
        await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                        {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"})
        await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                        {"i": org, "s": f"o{tag}", "n": "O", "o": user})
        await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                             "VALUES (:i,:o,:s,:n,:u)"),
                        {"i": brand, "o": org, "s": f"b{tag}", "n": "B", "u": user})
        await s.execute(
            text("INSERT INTO plan (slug, display_name, availability, is_default, is_active) "
                 "VALUES (:s,:d,'ga',false,true)"),
            {"s": plan_slug, "d": "Test Plan"},
        )
        if limit is not None:
            await s.execute(
                text("INSERT INTO plan_quota (plan_slug, usage_kind, monthly_limit) "
                     "VALUES (:p,'generation',:l)"),
                {"p": plan_slug, "l": limit},
            )
        await s.execute(
            text("INSERT INTO subscription (organization_id, plan_slug, status, period_start, period_end) "
                 "VALUES (:o,:p,'active',:ps,:pe)"),
            {"o": org, "p": plan_slug, "ps": now - timedelta(days=1), "pe": now + timedelta(days=30)},
        )
        await s.commit()
    plan_service.clear_cache()


async def _cleanup(org, user, tag):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.execute(text("DELETE FROM subscription WHERE plan_slug = :p"), {"p": f"tp{tag}"})
        await s.execute(text("DELETE FROM plan_quota WHERE plan_slug = :p"), {"p": f"tp{tag}"})
        await s.execute(text("DELETE FROM plan WHERE slug = :p"), {"p": f"tp{tag}"})
        await s.commit()
    plan_service.clear_cache()


@pytest_asyncio.fixture()
async def t():
    tag = uuid.uuid4().hex[:8]
    org, brand, user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # limit set per-test via the `limit` marker default; use a helper below.
    yield {"org": org, "brand": brand, "user": user, "tag": tag, "limit": 3}
    await _cleanup(org, user, tag)


def _ctx(t):
    return TenantContext(
        user_id=str(t["user"]), user_uuid=t["user"], organization_id=t["org"],
        brand_id=t["brand"], member_id=t["user"], role_slugs=frozenset(), permissions=frozenset(),
    )


async def _reserve_once(t, *, idem=None):
    """One full submission transaction (its own session/connection)."""
    async with SessionLocal() as s:
        try:
            job, reused = await rsv.reserve_and_create_job(
                s, tenant=_ctx(t), kind="content", request_payload={}, idempotency_key=idem
            )
            await s.commit()
            return ("ok", job.id, reused)
        except HTTPException as e:
            await s.rollback()
            return ("rejected", e.status_code, None)


async def _usage_count(org):
    async with SessionLocal() as s:
        return int((await s.execute(
            select(func.count()).select_from(UsageEvent).where(UsageEvent.organization_id == org)
        )).scalar_one())


async def _reservation_count(org, states=None):
    async with SessionLocal() as s:
        stmt = select(func.count()).select_from(QuotaReservation).where(QuotaReservation.organization_id == org)
        if states:
            stmt = stmt.where(QuotaReservation.state.in_(states))
        return int((await s.execute(stmt)).scalar_one())


# ---------------------------------------------------------------------
#  Basic behaviour (reserve / reject / no-UsageEvent / rollback)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_reserve_succeeds_and_creates_no_usage_event(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    r = await _reserve_once(t)
    assert r[0] == "ok"
    assert await _reservation_count(t["org"], (QR_ACTIVE,)) == 1
    assert await _usage_count(t["org"]) == 0  # a reservation is NOT a usage charge


@requires_pg
@pytest.mark.asyncio
async def test_reserve_rejects_when_exhausted(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=1)
    _enable_enforcement(monkeypatch)
    assert (await _reserve_once(t))[0] == "ok"
    rej = await _reserve_once(t)
    assert rej[0] == "rejected" and rej[1] == 402


@requires_pg
@pytest.mark.asyncio
async def test_rollback_leaves_no_reservation(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    async with SessionLocal() as s:
        await rsv.reserve_and_create_job(s, tenant=_ctx(t), kind="content", request_payload={}, idempotency_key=None)
        await s.rollback()
    assert await _reservation_count(t["org"]) == 0


@requires_pg
@pytest.mark.asyncio
async def test_enforcement_disabled_creates_no_reservation(t):
    # enforcement OFF (default) → behaves exactly like create_job.
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=1)
    get_settings.cache_clear()
    assert get_settings().billing_enforce_limits is False
    assert (await _reserve_once(t))[0] == "ok"
    assert (await _reserve_once(t))[0] == "ok"  # not blocked (enforcement off)
    assert await _reservation_count(t["org"]) == 0  # no reservations created


@requires_pg
@pytest.mark.asyncio
async def test_unlimited_plan_never_blocks(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=None)  # no plan_quota row = unlimited
    _enable_enforcement(monkeypatch)
    for _ in range(5):
        assert (await _reserve_once(t))[0] == "ok"


# ---------------------------------------------------------------------
#  GENUINE concurrency — the invariant under contention
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_two_concurrent_requests_only_one_wins_last_unit(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=1)
    _enable_enforcement(monkeypatch)
    results = await asyncio.gather(_reserve_once(t), _reserve_once(t))
    oks = [r for r in results if r[0] == "ok"]
    rejected = [r for r in results if r[0] == "rejected"]
    assert len(oks) == 1 and len(rejected) == 1 and rejected[0][1] == 402
    assert await _reservation_count(t["org"], (QR_ACTIVE,)) == 1  # invariant held


@requires_pg
@pytest.mark.asyncio
async def test_many_concurrent_cannot_over_reserve(monkeypatch, t):
    limit = 3
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=limit)
    _enable_enforcement(monkeypatch)
    results = await asyncio.gather(*[_reserve_once(t) for _ in range(10)])
    oks = sum(1 for r in results if r[0] == "ok")
    assert oks == limit  # exactly the limit succeeds — never more
    # Invariant: committed(0) + active <= limit.
    async with SessionLocal() as s:
        active = int((await s.execute(
            select(func.coalesce(func.sum(QuotaReservation.quantity), 0)).where(
                QuotaReservation.organization_id == t["org"],
                QuotaReservation.state == QR_ACTIVE,
            )
        )).scalar_one())
    assert active == limit


# ---------------------------------------------------------------------
#  Idempotency / duplicate submission
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_duplicate_idempotency_reserves_once(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    key = f"idem-{uuid.uuid4().hex}"
    r1 = await _reserve_once(t, idem=key)
    r2 = await _reserve_once(t, idem=key)
    assert r1[0] == "ok" and r2[0] == "ok"
    assert r1[1] == r2[1]  # same job reused
    assert await _reservation_count(t["org"], (QR_ACTIVE,)) == 1  # reserved once only


# ---------------------------------------------------------------------
#  Lifecycle: settle / release / retain
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_settlement_counts_usage_exactly_once(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    _ok, job_id, _ = await _reserve_once(t)
    # Simulate successful completion: settle + one UsageEvent, atomically.
    async with SessionLocal() as s:
        await s.execute(text("UPDATE generation_jobs SET status='completed' WHERE id = :j"), {"j": job_id})
        await rsv.settle_reservation(s, generation_job_id=job_id)
        await s.execute(
            text("INSERT INTO usage_event (organization_id, kind, quantity, generation_job_id, metadata) "
                 "VALUES (:o,'generation',1,:j,'{}'::jsonb)"),
            {"o": t["org"], "j": job_id},
        )
        await s.commit()
    async with SessionLocal() as s:
        st = await rsv.quota_status(s, organization_id=t["org"])
    # Settled reservation no longer counts as active; the UsageEvent counts once.
    assert st["active_reservations"] == 0
    assert st["committed_usage"] == 1
    assert st["available"] == 2  # limit 3 - 1 committed - 0 active


@requires_pg
@pytest.mark.asyncio
async def test_reconcile_releases_failed_job_with_no_provider_op(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    _ok, job_id, _ = await _reserve_once(t)
    async with SessionLocal() as s:
        await s.execute(text("UPDATE generation_jobs SET status='failed' WHERE id = :j"), {"j": job_id})
        await s.commit()
    async with SessionLocal() as s:
        stats = await rsv.reconcile_reservations(s)
    assert stats["released"] == 1
    assert await _reservation_count(t["org"], (QR_ACTIVE, QR_RECONCILIATION_REQUIRED)) == 0


@requires_pg
@pytest.mark.asyncio
async def test_reconcile_retains_failed_job_with_unknown_provider_op(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    _ok, job_id, _ = await _reserve_once(t)
    async with SessionLocal() as s:
        await s.execute(text("UPDATE generation_jobs SET status='failed' WHERE id = :j"), {"j": job_id})
        s.add(ProviderOperation(
            id=uuid.uuid4(), organization_id=t["org"], brand_id=t["brand"], generation_job_id=job_id,
            operation="llm", provider="openai", model="gpt-5.6", idempotency_key=f"k-{job_id}", state="unknown",
        ))
        await s.commit()
    async with SessionLocal() as s:
        stats = await rsv.reconcile_reservations(s)
    assert stats["retained"] == 1  # UNKNOWN outcome → capacity retained, NOT released
    assert await _reservation_count(t["org"], (QR_RECONCILIATION_REQUIRED,)) == 1


@requires_pg
@pytest.mark.asyncio
async def test_reconcile_settles_completed_job_backstop(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)
    _ok, job_id, _ = await _reserve_once(t)
    async with SessionLocal() as s:  # completed but inline-settle "missed"
        await s.execute(text("UPDATE generation_jobs SET status='completed' WHERE id = :j"), {"j": job_id})
        await s.commit()
    async with SessionLocal() as s:
        stats = await rsv.reconcile_reservations(s)
    assert stats["settled"] == 1


# ---------------------------------------------------------------------
#  Fail-closed + tenant isolation
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_fail_closed_db_error_rejects(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=3)
    _enable_enforcement(monkeypatch)

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(rsv, "_committed_usage", _boom)
    async with SessionLocal() as s:
        with pytest.raises(Exception) as exc:
            await rsv.reserve_and_create_job(s, tenant=_ctx(t), kind="content", request_payload={}, idempotency_key=None)
        await s.rollback()
    assert not isinstance(exc.value, type(None))  # an error propagated → rejected


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_reservations_do_not_share_capacity(monkeypatch, t):
    await _seed(t["org"], t["brand"], t["user"], t["tag"], limit=1)
    tag2 = uuid.uuid4().hex[:8]
    o2, b2, u2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _seed(o2, b2, u2, tag2, limit=1)
    t2 = {"org": o2, "brand": b2, "user": u2, "tag": tag2}
    try:
        _enable_enforcement(monkeypatch)
        assert (await _reserve_once(t))[0] == "ok"    # org A uses its 1 unit
        assert (await _reserve_once(t))[0] == "rejected"  # A exhausted
        assert (await _reserve_once(t2))[0] == "ok"   # org B unaffected (own quota)
    finally:
        await _cleanup(o2, u2, tag2)
