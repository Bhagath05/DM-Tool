"""P0-4F.17E.6 — quota_reservation RLS policy ENFORCEMENT (resolves F-9).

Proves the ``rls_tenant_isolation_quota_reservation`` policy (migration 0089)
actually ENFORCES organization isolation on the REAL ``quota_reservation`` table,
exercised through a genuine NON-SUPERUSER role — the disposable DB's bootstrap
``aicmo`` role is a superuser and bypasses RLS unconditionally, so enforcement can
only be proven on a non-superuser role (exactly what the app role must be in
production).

It also proves the maintenance reconcile sweep still works AND stays tenant-
isolated under RLS-on: its cross-org discovery uses the documented transaction-
local bypass (read-only enumeration), while every state transition is scoped to
its own org via ``set_org_context`` — so a superuser bypass is never needed and
the writes never cross tenants.

A name-only policy check is insufficient (that is
``test_rls_policies.py::test_real_policies_installed_by_migration``); these tests
assert real enforcement semantics. Skips when PG is unreachable. No paid calls.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from aicmo.db.session import SessionLocal
from aicmo.modules.billing import reservation as rsv


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


async def _seed_org(s, tag: str, *, job_status: str):
    """Create user+org+brand+a terminal generation job+an ACTIVE reservation.
    Returns (org_id, job_id, reservation_id)."""
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job, resv = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    await s.execute(
        text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
        {"i": user, "c": f"rc{tag}", "e": f"{tag}@rls.local"},
    )
    await s.execute(
        text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
        {"i": org, "s": f"ro{tag}", "n": "O", "o": user},
    )
    await s.execute(
        text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
             "VALUES (:i,:o,:s,:n,:u)"),
        {"i": brand, "o": org, "s": f"rb{tag}", "n": "B", "u": user},
    )
    await s.execute(
        text("INSERT INTO generation_jobs "
             "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload, "
             " started_at, finished_at) "
             "VALUES (:i,:o,:b,:u,'content',:st, '{}'::jsonb, :ts, :ts)"),
        {"i": job, "o": org, "b": brand, "u": user, "st": job_status, "ts": now},
    )
    await s.execute(
        text("INSERT INTO quota_reservation "
             "(id, organization_id, brand_id, generation_job_id, usage_kind, quantity, "
             " period_start, state) "
             "VALUES (:i,:o,:b,:j,'generation',1,:ps,'active')"),
        {"i": resv, "o": org, "b": brand, "j": job, "ps": now},
    )
    return org, job, resv


@pytest_asyncio.fixture()
async def rls_quota(monkeypatch):
    """Seed two orgs' reservations, FORCE RLS on the REAL quota_reservation table,
    and yield a NON-SUPERUSER session so the policy is actually enforced."""
    from aicmo.db import rls as _rls

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)  # emulate DB_RLS_ENABLED=true

    async with SessionLocal() as s:  # superuser: one-time setup (bypasses RLS)
        await s.execute(text(_rls.FUNCTIONS_SQL))  # idempotent; already from 0032
        # org A: a COMPLETED job (sweep → settle). org B: a FAILED job, no
        # provider op (sweep → release).
        org_a, job_a, resv_a = await _seed_org(s, uuid.uuid4().hex[:8], job_status="completed")
        org_b, job_b, resv_b = await _seed_org(s, uuid.uuid4().hex[:8], job_status="failed")
        # Enforce the real policy installed by migration 0089 on the real table.
        await s.execute(text("ALTER TABLE quota_reservation ENABLE ROW LEVEL SECURITY"))
        await s.execute(text("ALTER TABLE quota_reservation FORCE ROW LEVEL SECURITY"))
        await s.execute(text(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rlsprobe') "
            "THEN CREATE ROLE rlsprobe LOGIN PASSWORD 'rlsprobe' NOSUPERUSER; END IF; END $$"
        ))
        await s.execute(text("GRANT USAGE ON SCHEMA public TO rlsprobe"))
        await s.execute(text(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON quota_reservation TO rlsprobe"
        ))
        await s.execute(text("GRANT SELECT ON generation_jobs TO rlsprobe"))
        await s.execute(text("GRANT SELECT ON provider_operations TO rlsprobe"))
        await s.execute(text(
            "GRANT EXECUTE ON FUNCTION app_current_org(), app_current_user(), "
            "app_rls_bypassed() TO rlsprobe"
        ))
        await s.commit()

    ns_dsn = os.environ["TEST_DATABASE_URL"].replace("aicmo:aicmo@", "rlsprobe:rlsprobe@")
    engine = create_async_engine(ns_dsn)
    ns_session = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield {
            "org_a": org_a, "job_a": job_a, "resv_a": resv_a,
            "org_b": org_b, "job_b": job_b, "resv_b": resv_b,
            "Session": ns_session,
        }
    finally:
        await engine.dispose()
        async with SessionLocal() as s:
            await s.execute(text("ALTER TABLE quota_reservation NO FORCE ROW LEVEL SECURITY"))
            await s.execute(text("ALTER TABLE quota_reservation DISABLE ROW LEVEL SECURITY"))
            # FK order: reservation → job → brand → org → user. CASCADE from org
            # covers brand/job/reservation; delete users last.
            for org in (org_a, org_b):
                await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
            await s.execute(text("DELETE FROM users WHERE email LIKE '%@rls.local'"))
            await s.execute(text("DROP OWNED BY rlsprobe CASCADE"))
            await s.execute(text("DROP ROLE IF EXISTS rlsprobe"))
            await s.commit()


# ---------------------------------------------------------------------
#  Enforcement matrix (non-superuser, FORCE RLS on the real table).
# ---------------------------------------------------------------------


async def _ids_visible(ns_session, org, _rls):
    async with ns_session() as s:
        await _rls.set_org_context(s, organization_id=org)
        rows = (await s.execute(text("SELECT id FROM quota_reservation"))).scalars().all()
    return {str(r) for r in rows}


@requires_pg
@pytest.mark.asyncio
async def test_org_reads_only_its_own_reservations(rls_quota):
    """(1,2,3) A sees only A; B sees only B — cross-tenant reads isolated."""
    from aicmo.db import rls as _rls

    a_ids = await _ids_visible(rls_quota["Session"], rls_quota["org_a"], _rls)
    b_ids = await _ids_visible(rls_quota["Session"], rls_quota["org_b"], _rls)
    assert a_ids == {str(rls_quota["resv_a"])}
    assert b_ids == {str(rls_quota["resv_b"])}
    assert str(rls_quota["resv_b"]) not in a_ids  # A cannot see B
    assert str(rls_quota["resv_a"]) not in b_ids  # B cannot see A


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_insert_rejected(rls_quota):
    """(4) Under org A context, inserting a row owned by org B fails WITH CHECK."""
    from aicmo.db import rls as _rls

    with pytest.raises(Exception):  # noqa: B017 — psycopg raises on WITH CHECK violation
        async with rls_quota["Session"]() as s:
            await _rls.set_org_context(s, organization_id=rls_quota["org_a"])
            await s.execute(
                text("INSERT INTO quota_reservation "
                     "(id, organization_id, generation_job_id, usage_kind, quantity, period_start, state) "
                     "VALUES (:i,:o,:j,'generation',1, now(), 'active')"),
                {"i": uuid.uuid4(), "o": rls_quota["org_b"], "j": rls_quota["job_b"]},
            )
            await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_update_is_invisible(rls_quota):
    """(5) Under org A context, an UPDATE targeting org B's row affects 0 rows
    (USING hides it) — B's reservation is untouched."""
    from aicmo.db import rls as _rls

    async with rls_quota["Session"]() as s:
        await _rls.set_org_context(s, organization_id=rls_quota["org_a"])
        res = await s.execute(
            text("UPDATE quota_reservation SET state='released' WHERE id = :i"),
            {"i": rls_quota["resv_b"]},
        )
        await s.commit()
        assert res.rowcount == 0
    # Confirm B's row is still 'active' (verified as superuser).
    async with SessionLocal() as s:
        state = (await s.execute(
            text("SELECT state FROM quota_reservation WHERE id = :i"), {"i": rls_quota["resv_b"]}
        )).scalar_one()
    assert state == "active"


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_delete_is_invisible(rls_quota):
    """(6) Under org A context, a DELETE targeting org B's row affects 0 rows."""
    from aicmo.db import rls as _rls

    async with rls_quota["Session"]() as s:
        await _rls.set_org_context(s, organization_id=rls_quota["org_a"])
        res = await s.execute(
            text("DELETE FROM quota_reservation WHERE id = :i"), {"i": rls_quota["resv_b"]}
        )
        await s.commit()
        assert res.rowcount == 0
    async with SessionLocal() as s:
        n = (await s.execute(
            text("SELECT count(*) FROM quota_reservation WHERE id = :i"), {"i": rls_quota["resv_b"]}
        )).scalar_one()
    assert n == 1  # still there


@requires_pg
@pytest.mark.asyncio
async def test_missing_context_reads_nothing(rls_quota):
    """(7) No org context → fails closed (zero rows visible)."""
    async with rls_quota["Session"]() as s:
        n = (await s.execute(text("SELECT count(*) FROM quota_reservation"))).scalar_one()
    assert n == 0


@requires_pg
@pytest.mark.asyncio
async def test_missing_context_cannot_insert(rls_quota):
    """(8) No org context → INSERT of a tenant-owned row fails WITH CHECK."""
    with pytest.raises(Exception):  # noqa: B017
        async with rls_quota["Session"]() as s:
            await s.execute(
                text("INSERT INTO quota_reservation "
                     "(id, organization_id, generation_job_id, usage_kind, quantity, period_start, state) "
                     "VALUES (:i,:o,:j,'generation',1, now(), 'active')"),
                {"i": uuid.uuid4(), "o": rls_quota["org_a"], "j": rls_quota["job_a"]},
            )
            await s.commit()


# ---------------------------------------------------------------------
#  Transaction-local / SAVEPOINT context semantics (non-superuser).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_context_is_transaction_local(rls_quota):
    """(11) A rollback clears SET LOCAL context → a fresh txn sees nothing."""
    from aicmo.db import rls as _rls

    async with rls_quota["Session"]() as s:
        await _rls.set_org_context(s, organization_id=rls_quota["org_a"])
        assert (await s.execute(text("SELECT count(*) FROM quota_reservation"))).scalar_one() == 1
        await s.rollback()  # context cleared
        n = (await s.execute(text("SELECT count(*) FROM quota_reservation"))).scalar_one()
    assert n == 0


@requires_pg
@pytest.mark.asyncio
async def test_savepoint_rollback_preserves_outer_context(rls_quota):
    """(12) A nested-SAVEPOINT rollback does not clear the outer authorized org
    context — the outer transaction still scopes correctly to org A."""
    from aicmo.db import rls as _rls

    async with rls_quota["Session"]() as s:
        await _rls.set_org_context(s, organization_id=rls_quota["org_a"])
        assert (await s.execute(text("SELECT count(*) FROM quota_reservation"))).scalar_one() == 1
        try:
            async with s.begin_nested():
                # Force a statement error inside the SAVEPOINT, then roll it back.
                await s.execute(text("SELECT 1/0"))
        except Exception:
            pass
        # Outer context intact → still sees exactly A's one row.
        n = (await s.execute(text("SELECT count(*) FROM quota_reservation"))).scalar_one()
    assert n == 1


# ---------------------------------------------------------------------
#  Maintenance reconcile under RLS-on (non-superuser) — needs the bypass
#  guard on discovery; writes stay per-org scoped (isolation preserved).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_reconcile_sweep_works_and_isolates_under_rls(rls_quota):
    """(9,10,15) reconcile_reservations, run as the NON-SUPERUSER role with RLS
    forced on quota_reservation, settles org A's completed-job reservation and
    releases org B's failed-job reservation — proving the cross-org discovery
    bypass works AND each write was scoped to its own org (no cross-tenant write).
    Without the discovery bypass this sweep would see zero candidates under RLS."""
    ns_session = rls_quota["Session"]
    async with ns_session() as s:
        stats = await rsv.reconcile_reservations(s)

    # The sweep transitioned exactly the two terminal-job reservations.
    assert stats["settled"] >= 1
    assert stats["released"] >= 1

    # Verify final states as superuser (ground truth).
    async with SessionLocal() as s:
        a_state = (await s.execute(
            text("SELECT state FROM quota_reservation WHERE id = :i"), {"i": rls_quota["resv_a"]}
        )).scalar_one()
        b_state = (await s.execute(
            text("SELECT state FROM quota_reservation WHERE id = :i"), {"i": rls_quota["resv_b"]}
        )).scalar_one()
    assert a_state == "settled"   # completed job → settled (org A)
    assert b_state == "released"  # failed job, no provider op → released (org B)


@requires_pg
@pytest.mark.asyncio
async def test_reconcile_is_idempotent_under_rls(rls_quota):
    """(15) A second sweep transitions nothing (terminal states are final)."""
    ns_session = rls_quota["Session"]
    async with ns_session() as s:
        await rsv.reconcile_reservations(s)
    async with ns_session() as s:
        again = await rsv.reconcile_reservations(s)
    assert again == {"settled": 0, "released": 0, "retained": 0}
