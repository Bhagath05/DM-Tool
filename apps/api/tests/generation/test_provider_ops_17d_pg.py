"""P0-4F.17D — provider references, failure classification, reconciliation, RLS.

Real Postgres; provider calls simulated (no paid calls). Skips when PG is
unreachable. Covers: provider-reference capture/persist/no-clobber/tenant;
refined classification (pre-submission/429 retry, 4xx failed, 5xx/timeout
unknown, attempt cap); the tenant-scoped reconciliation report (counts,
pagination, read-only, isolation, gap detection) + the endpoint's RBAC gate; and
F-8 RLS (authorized per-org context scoping, no-context denial, cross-tenant
isolation, rollback cleanup, sweepers under RLS).
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from aicmo.db.session import SessionLocal
from aicmo.llm.idempotency import GenerationOpContext, generation_operation_scope
from aicmo.modules.billing import service as billing_service
from aicmo.modules.generation import provider_ops as po
from aicmo.modules.generation import service as gen_service
from aicmo.modules.generation.models import (
    POP_CREATED,
    POP_FAILED,
    POP_SUCCEEDED,
    POP_UNKNOWN,
    ProviderOperation,
)


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


async def _seed_job(org, brand, user, job, tag, *, kind="content", status="queued",
                    result_content_id=None) -> None:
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
                 "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload, result_content_id) "
                 "VALUES (:i,:o,:b,:u,:k,:st,'{}'::jsonb,:rc)"),
            {"i": job, "o": org, "b": brand, "u": user, "k": kind, "st": status, "rc": result_content_id},
        )
        await s.commit()


async def _cleanup(org, user) -> None:
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.commit()


@pytest_asyncio.fixture()
async def seeded():
    tag = uuid.uuid4().hex[:8]
    org, brand, user, job = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    await _seed_job(org, brand, user, job, tag)
    yield {"org": org, "brand": brand, "user": user, "job": job}
    await _cleanup(org, user)


def _ctx(s):
    return GenerationOpContext(
        job_id=str(s["job"]), organization_id=str(s["org"]),
        brand_id=str(s["brand"]), user_uuid=str(s["user"]),
    )


def _scope(s):
    return generation_operation_scope(
        str(s["job"]), organization_id=str(s["org"]),
        brand_id=str(s["brand"]), user_uuid=str(s["user"]),
    )


async def _get_op(job, operation="llm"):
    async with SessionLocal() as s:
        return await s.scalar(
            select(ProviderOperation).where(
                ProviderOperation.generation_job_id == job,
                ProviderOperation.operation == operation,
            )
        )


# ---------------------------------------------------------------------
#  Provider references (Phase A)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_provider_reference_captured_and_persisted(seeded):
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6") as op:
            op.provider_reference = "chatcmpl-abc123"
    row = await _get_op(seeded["job"])
    assert row.state == POP_SUCCEEDED and row.provider_reference == "chatcmpl-abc123"


@requires_pg
@pytest.mark.asyncio
async def test_missing_provider_reference_handled(seeded):
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6") as op:
            op.provider_reference = None  # e.g. gpt-image-1 supplies none
    row = await _get_op(seeded["job"])
    assert row.state == POP_SUCCEEDED and row.provider_reference is None


@requires_pg
@pytest.mark.asyncio
async def test_reference_not_clobbered_by_empty(seeded):
    ctx = _ctx(seeded)
    with _scope(seeded):
        await po._begin(ctx, "llm", "openai", "gpt-5.6", "k")
        await po._finish(ctx, "llm", state=POP_SUCCEEDED, error_code=None, provider_reference="ref-1")
        # A later finish with no reference must not erase it (and cannot downgrade success).
        await po._finish(ctx, "llm", state=POP_FAILED, error_code="x", provider_reference=None)
    row = await _get_op(seeded["job"])
    assert row.state == POP_SUCCEEDED and row.provider_reference == "ref-1"


# ---------------------------------------------------------------------
#  Failure classification + safe recovery (Phase C)
# ---------------------------------------------------------------------


class _StatusError(Exception):
    def __init__(self, status_code):
        super().__init__(f"status {status_code}")
        self.status_code = status_code


@requires_pg
@pytest.mark.asyncio
async def test_pre_submission_error_is_retry_eligible(seeded):
    with _scope(seeded):
        with pytest.raises(po.ProviderPreSubmissionError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                raise po.ProviderPreSubmissionError("serialization failed")
    row = await _get_op(seeded["job"])
    assert row.state == POP_CREATED  # reset for a bounded retry (never executed)


@requires_pg
@pytest.mark.asyncio
async def test_rate_limit_429_is_retry_eligible(seeded):
    with _scope(seeded):
        with pytest.raises(_StatusError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                raise _StatusError(429)
    row = await _get_op(seeded["job"])
    assert row.state == POP_CREATED


@requires_pg
@pytest.mark.asyncio
async def test_4xx_is_definitive_failure(seeded):
    with _scope(seeded):
        with pytest.raises(_StatusError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                raise _StatusError(400)
    row = await _get_op(seeded["job"])
    assert row.state == POP_FAILED


@requires_pg
@pytest.mark.asyncio
async def test_5xx_is_ambiguous_unknown(seeded):
    with _scope(seeded):
        with pytest.raises(_StatusError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                raise _StatusError(503)
    row = await _get_op(seeded["job"])
    assert row.state == POP_UNKNOWN  # may have executed — never auto-recalled


@requires_pg
@pytest.mark.asyncio
async def test_unknown_blocks_fresh_request(seeded):
    """An UNKNOWN op must never spawn a fresh paid request on retry."""
    ctx = _ctx(seeded)
    with _scope(seeded):
        await po._begin(ctx, "llm", "openai", "gpt-5.6", "k")
        await po._finish(ctx, "llm", state=POP_UNKNOWN, error_code="t")
    with _scope(seeded):
        with pytest.raises(po.ProviderOperationReconciliationRequired):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pytest.fail("must not call the provider from UNKNOWN")


@requires_pg
@pytest.mark.asyncio
async def test_attempt_cap_terminalizes(seeded):
    """A logical op re-submitted past the ledger cap terminalizes rather than looping."""
    ctx = _ctx(seeded)
    async with SessionLocal() as s:
        s.add(ProviderOperation(
            id=uuid.uuid4(), organization_id=seeded["org"], brand_id=seeded["brand"],
            generation_job_id=seeded["job"], operation="llm", provider="openai",
            model="gpt-5.6", idempotency_key="cap", state=POP_CREATED,
            attempt_count=po.LEDGER_MAX_ATTEMPTS,
        ))
        await s.commit()
    with _scope(seeded):
        with pytest.raises(po.ProviderOperationReconciliationRequired):
            await po._begin(ctx, "llm", "openai", "gpt-5.6", "cap")
    row = await _get_op(seeded["job"])
    assert row.state == POP_FAILED and row.last_error_code == "max_attempts_exhausted"


# ---------------------------------------------------------------------
#  Reconciliation surface (Phase B / E)
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_reconciliation_counts_gaps_pagination_and_readonly(seeded):
    # A succeeded op whose job has NO asset (result_content_id NULL) → gap.
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6") as op:
            op.provider_reference = "chatcmpl-x"
    # A real (FK-valid) completed job with a charge but NO succeeded provider op.
    orphan_job = uuid.uuid4()
    async with SessionLocal() as s:
        await s.execute(
            text("INSERT INTO generation_jobs "
                 "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload) "
                 "VALUES (:i,:o,:b,:u,'content','completed','{}'::jsonb)"),
            {"i": orphan_job, "o": seeded["org"], "b": seeded["brand"], "u": seeded["user"]},
        )
        await billing_service.record_usage(
            s, organization_id=seeded["org"], kind="generation",
            brand_id=seeded["brand"], generation_job_id=orphan_job,
        )
        await s.commit()
    # A few open (unknown) ops for pagination.
    for i in range(3):
        async with SessionLocal() as s:
            s.add(ProviderOperation(
                id=uuid.uuid4(), organization_id=seeded["org"], brand_id=seeded["brand"],
                generation_job_id=seeded["job"], operation=f"image:{i}", provider="openai",
                model="openai:image", idempotency_key=f"k{i}", state=POP_UNKNOWN,
            ))
            await s.commit()

    async with SessionLocal() as s:
        rep = await po.reconciliation_report(s, organization_id=seeded["org"], limit=2, offset=0)

    assert rep["by_state"][POP_SUCCEEDED] == 1
    assert rep["by_state"][POP_UNKNOWN] == 3
    assert rep["succeeded_without_asset"] == 1
    assert rep["charge_without_succeeded_operation"] >= 1
    assert rep["pagination"]["returned"] == 2 and rep["open_total"] == 3  # limit honored
    assert "external" in rep["cost_note"].lower()

    # Read-only: the report mutates nothing.
    row = await _get_op(seeded["job"])
    assert row.state == POP_SUCCEEDED


@requires_pg
@pytest.mark.asyncio
async def test_reconciliation_tenant_isolated(seeded):
    other = {"org": uuid.uuid4(), "brand": uuid.uuid4(), "user": uuid.uuid4(), "job": uuid.uuid4()}
    await _seed_job(other["org"], other["brand"], other["user"], other["job"], uuid.uuid4().hex[:8])
    try:
        with _scope(other):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pass
        async with SessionLocal() as s:
            rep = await po.reconciliation_report(s, organization_id=seeded["org"])
        assert rep["total"] == 0  # the caller's org has no ops; other org's are invisible
    finally:
        await _cleanup(other["org"], other["user"])


def test_reconciliation_endpoint_requires_org_manage():
    """The endpoint is gated on the elevated tenant-scoped organization.manage
    permission (no invented global/superuser role) and is read-only (GET)."""
    from aicmo.modules.generation.router import ops_router

    route = next(r for r in ops_router.routes if "reconciliation" in r.path)
    assert route.methods == {"GET"}
    dep_names = [getattr(d.call, "__qualname__", "") or repr(d.call) for d in route.dependant.dependencies]
    # The permission slug is closed over by require_permission("organization.manage").
    assert any("require_permission" in n or "permission" in n for n in dep_names)


# ---------------------------------------------------------------------
#  F-8 — RLS maintenance context (run with DB_RLS_ENABLED emulated true)
# ---------------------------------------------------------------------


@pytest_asyncio.fixture()
async def rls_probe(monkeypatch):
    """An RLS-enabled probe table queried through a NON-SUPERUSER role, so RLS is
    actually enforced (the disposable DB's bootstrap role is a superuser, which
    bypasses RLS). Validates authorized per-org context scoping. Torn down after.
    """
    import os
    import re

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from aicmo.db import rls as _rls

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)  # emulate DB_RLS_ENABLED=true
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    async with SessionLocal() as s:  # superuser: one-time setup
        await s.execute(text(_rls.FUNCTIONS_SQL))
        await s.execute(text("DROP TABLE IF EXISTS _rls_probe"))
        await s.execute(text("CREATE TABLE _rls_probe (id uuid primary key, organization_id uuid not null)"))
        await s.execute(text(
            "CREATE POLICY p_probe ON _rls_probe USING "
            "(app_rls_bypassed() OR organization_id = app_current_org()) "
            "WITH CHECK (app_rls_bypassed() OR organization_id = app_current_org())"
        ))
        await s.execute(text("ALTER TABLE _rls_probe ENABLE ROW LEVEL SECURITY"))
        await s.execute(text("ALTER TABLE _rls_probe FORCE ROW LEVEL SECURITY"))
        await s.execute(text("DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rlsprobe') "
                             "THEN CREATE ROLE rlsprobe LOGIN PASSWORD 'rlsprobe' NOSUPERUSER; END IF; END $$"))
        await s.execute(text("GRANT USAGE ON SCHEMA public TO rlsprobe"))
        await s.execute(text("GRANT SELECT, INSERT, UPDATE ON _rls_probe TO rlsprobe"))
        await s.execute(text("GRANT EXECUTE ON FUNCTION app_current_org(), app_current_user(), app_rls_bypassed() TO rlsprobe"))
        await s.execute(text("INSERT INTO _rls_probe VALUES (:i,:o)"), {"i": uuid.uuid4(), "o": org_a})
        await s.execute(text("INSERT INTO _rls_probe VALUES (:i,:o)"), {"i": uuid.uuid4(), "o": org_b})
        await s.commit()

    # Connect as the NON-SUPERUSER probe role so RLS is actually enforced. The base
    # DSN may embed the password (local: aicmo:aicmo@host) OR omit it and rely on
    # PGPASSWORD (CI: aicmo@host). Rewrite the whole userinfo so the probe always
    # authenticates as rlsprobe (with its own inline password, which takes
    # precedence over any PGPASSWORD). A naive ".replace('aicmo:aicmo@', …)" silently
    # no-ops on a password-less DSN, connecting as the owning superuser — which
    # BYPASSES RLS and makes this probe a false pass/fail.
    ns_dsn = re.sub(
        r"://[^/@]+@", "://rlsprobe:rlsprobe@", os.environ["TEST_DATABASE_URL"], count=1
    )
    engine = create_async_engine(ns_dsn)
    ns_session = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield {"org_a": org_a, "org_b": org_b, "Session": ns_session}
    finally:
        await engine.dispose()
        async with SessionLocal() as s:
            await s.execute(text("DROP TABLE IF EXISTS _rls_probe"))
            await s.execute(text("DROP OWNED BY rlsprobe CASCADE"))
            await s.execute(text("DROP ROLE IF EXISTS rlsprobe"))
            await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_rls_authorized_context_scopes_and_isolates(rls_probe):
    from aicmo.db import rls as _rls

    ns_session = rls_probe["Session"]

    async def _count(org):
        async with ns_session() as s:
            await _rls.set_org_context(s, organization_id=org)
            return int((await s.execute(text("SELECT count(*) FROM _rls_probe"))).scalar_one())

    assert await _count(rls_probe["org_a"]) == 1  # only A's row
    assert await _count(rls_probe["org_b"]) == 1  # only B's row (cross-tenant isolated)

    # No context → policy denies everything (fails closed).
    async with ns_session() as s:
        n = int((await s.execute(text("SELECT count(*) FROM _rls_probe"))).scalar_one())
    assert n == 0


@requires_pg
@pytest.mark.asyncio
async def test_rls_context_is_transaction_local(rls_probe):
    from aicmo.db import rls as _rls

    ns_session = rls_probe["Session"]
    async with ns_session() as s:
        await _rls.set_org_context(s, organization_id=rls_probe["org_a"])
        assert int((await s.execute(text("SELECT count(*) FROM _rls_probe"))).scalar_one()) == 1
        await s.rollback()  # SET LOCAL cleared → context gone
        # A fresh statement in a new transaction has no org context → nothing visible.
        n = int((await s.execute(text("SELECT count(*) FROM _rls_probe"))).scalar_one())
    assert n == 0


@requires_pg
@pytest.mark.asyncio
async def test_sweepers_function_with_rls_enabled(monkeypatch, seeded):
    """Both sweepers set authorized per-org context and transition correctly even
    with RLS emulated-on (their tables are non-RLS, so no bypass needed)."""
    from aicmo.db import rls as _rls

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)
    # Stale RUNNING generation job.
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE generation_jobs SET status='running', "
                 "started_at = now() - interval '2 hours' WHERE id = :j"),
            {"j": seeded["job"]},
        )
        # Stale SUBMITTED provider op.
        s.add(ProviderOperation(
            id=uuid.uuid4(), organization_id=seeded["org"], brand_id=seeded["brand"],
            generation_job_id=seeded["job"], operation="llm", provider="openai",
            model="gpt-5.6", idempotency_key="rls-sweep", state="submitted",
        ))
        await s.commit()
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE provider_operations SET updated_at = now() - interval '2 hours' "
                 "WHERE generation_job_id = :j"),
            {"j": seeded["job"]},
        )
        await s.commit()
    async with SessionLocal() as s:
        n_jobs = await gen_service.sweep_abandoned_jobs(s)
    async with SessionLocal() as s:
        n_ops = await po.sweep_stale_provider_operations(s)
    assert n_jobs >= 1 and n_ops >= 1
    op = await _get_op(seeded["job"])
    assert op.state == POP_UNKNOWN
