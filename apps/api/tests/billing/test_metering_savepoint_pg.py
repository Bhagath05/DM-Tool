"""P0-4F.17E.2 — metering SAVEPOINT isolation (resolves F-3).

Real Postgres. Proves a metering DB failure rolls back ONLY the nested
transaction, leaving the outer generation transaction usable (asset/job
completion still commit), while successful metering stays atomic with the outer
transaction. No paid provider calls. Skips when PG is unreachable.
"""

from __future__ import annotations

import contextlib
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from aicmo.db.session import SessionLocal
from aicmo.llm.idempotency import generation_operation_scope
from aicmo.modules.billing import billing_live
from aicmo.modules.billing.models import UsageEvent


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")

_BOGUS_ORG = uuid.UUID("00000000-0000-0000-0000-0000deadbeef")  # not in organizations → FK fault


async def _seed(org, brand, user, job, tag):
    async with SessionLocal() as s:
        await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                        {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"})
        await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                        {"i": org, "s": f"o{tag}", "n": "O", "o": user})
        await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                             "VALUES (:i,:o,:s,:n,:u)"),
                        {"i": brand, "o": org, "s": f"b{tag}", "n": "B", "u": user})
        await s.execute(
            text("INSERT INTO generation_jobs "
                 "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload) "
                 "VALUES (:i,:o,:b,:u,'content','running','{}'::jsonb)"),
            {"i": job, "o": org, "b": brand, "u": user},
        )
        await s.commit()


async def _cleanup(org, user):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.commit()


@pytest_asyncio.fixture()
async def t():
    tag = uuid.uuid4().hex[:8]
    org, brand, user, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _seed(org, brand, user, job, tag)
    yield {"org": org, "brand": brand, "user": user, "job": job}
    await _cleanup(org, user)


async def _usage_count(org) -> int:
    async with SessionLocal() as s:
        return int((await s.execute(
            select(func.count()).select_from(UsageEvent).where(UsageEvent.organization_id == org)
        )).scalar_one())


def _scope(t):
    return generation_operation_scope(
        str(t["job"]), organization_id=str(t["org"]), brand_id=str(t["brand"]), user_uuid=str(t["user"])
    )


@contextlib.asynccontextmanager
async def _scoped_session(t):
    """A fresh AsyncSession opened inside the (sync) generation scope so metering
    picks up the generation_job_id correlation from the contextvar."""
    with _scope(t):
        async with SessionLocal() as s:
            yield s


# ---------------------------------------------------------------------
#  Success semantics (Tests 1, 8, 12, 25)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_metering_success_persists_correlated_and_atomic(t):
    async with _scoped_session(t) as s:
        await billing_live.record_metered(
            s, organization_id=t["org"], kind="generation", brand_id=t["brand"]
        )
        await s.commit()
    async with SessionLocal() as s:
        ue = await s.scalar(select(UsageEvent).where(UsageEvent.organization_id == t["org"]))
    assert ue is not None
    assert ue.generation_job_id == t["job"]  # correlated via the scope
    assert ue.brand_id == t["brand"]
    assert await _usage_count(t["org"]) == 1  # exactly one


@requires_pg
@pytest.mark.asyncio
async def test_successful_metering_rolls_back_with_outer(t):
    """Released SAVEPOINT work is still part of the outer txn → an outer rollback
    discards the usage_event (metering stays atomic with the generation)."""
    async with _scoped_session(t) as s:
        await billing_live.record_metered(s, organization_id=t["org"], kind="generation", brand_id=t["brand"])
        await s.rollback()
    assert await _usage_count(t["org"]) == 0


# ---------------------------------------------------------------------
#  Failure isolation (Tests 2, 3, 4, 18, 21, 24)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_constraint_failure_isolated_outer_usable(t):
    """A metering FK violation rolls back ONLY the savepoint; the outer txn stays
    usable and a subsequent valid metering + commit succeeds (one usage_event)."""
    async with _scoped_session(t) as s:
        # Metering fault: a bogus org violates usage_event.organization_id FK.
        await billing_live.record_metered(s, organization_id=_BOGUS_ORG, kind="generation", brand_id=None)
        # Outer transaction must still be usable (no InFailedSqlTransaction).
        assert int((await s.execute(text("SELECT 1"))).scalar_one()) == 1
        # And a real metering write now succeeds.
        await billing_live.record_metered(s, organization_id=t["org"], kind="generation", brand_id=t["brand"])
        await s.commit()
    assert await _usage_count(t["org"]) == 1
    assert await _usage_count(_BOGUS_ORG) == 0  # the failed write persisted nothing


@requires_pg
@pytest.mark.asyncio
async def test_asset_persists_after_metering_failure(t):
    """After an isolated metering failure, the generation 'asset' (a job-completion
    write here) still commits."""
    async with _scoped_session(t) as s:
        await billing_live.record_metered(s, organization_id=_BOGUS_ORG, kind="generation", brand_id=None)
        # Simulate asset/job-completion persistence on the SAME (still-usable) txn.
        await s.execute(
            text("UPDATE generation_jobs SET status='completed' WHERE id = :j"), {"j": t["job"]}
        )
        await s.commit()
    async with SessionLocal() as s:
        st = (await s.execute(text("SELECT status FROM generation_jobs WHERE id = :j"), {"j": t["job"]})).scalar_one()
    assert st == "completed"  # generation succeeded despite the metering fault


@requires_pg
@pytest.mark.asyncio
async def test_invalid_input_isolated_outer_usable(t):
    """Invalid metering input (quantity <= 0 → ValueError before any DB write) is
    isolated; the outer transaction remains usable."""
    async with _scoped_session(t) as s:
        await billing_live.record_metered(s, organization_id=t["org"], kind="generation", quantity=0)
        assert int((await s.execute(text("SELECT 1"))).scalar_one()) == 1
        await s.commit()
    assert await _usage_count(t["org"]) == 0  # nothing charged


# ---------------------------------------------------------------------
#  RLS context preservation across the savepoint rollback (Tests 14, 16, 17)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_savepoint_rollback_preserves_outer_org_context(monkeypatch, t):
    """With RLS emulated-on, a metering failure's SAVEPOINT rollback must NOT clear
    the outer transaction's authorized org context (SET LOCAL set before the
    savepoint survives ROLLBACK TO SAVEPOINT)."""
    from aicmo.db import rls as _rls

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)
    async with _scoped_session(t) as s:
        await _rls.set_org_context(s, organization_id=t["org"])
        # Metering fault inside a savepoint.
        await billing_live.record_metered(s, organization_id=_BOGUS_ORG, kind="generation", brand_id=None)
        # Outer org context preserved.
        org_now = (await s.execute(text("SELECT current_setting('app.current_org_id', true)"))).scalar_one()
        assert org_now == str(t["org"])
        # And a correctly-scoped metering write still succeeds.
        await billing_live.record_metered(s, organization_id=t["org"], kind="generation", brand_id=t["brand"])
        await s.commit()
    assert await _usage_count(t["org"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_metering_writes_to_the_given_org_only(t):
    """Metering writes are scoped to the org passed by the (server-resolved)
    caller — the usage_event carries exactly that org, never another tenant's."""
    async with _scoped_session(t) as s:
        await billing_live.record_metered(s, organization_id=t["org"], kind="generation", brand_id=t["brand"])
        await s.commit()
    async with SessionLocal() as s:
        rows = (await s.execute(select(UsageEvent.organization_id).where(UsageEvent.organization_id == t["org"]))).scalars().all()
    assert rows == [t["org"]]
