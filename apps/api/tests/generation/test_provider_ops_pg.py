"""P0-4F.17C — durable provider-operation ledger, verified on real Postgres.

Drives the shared ledger service directly with SIMULATED provider calls (no real
or paid provider calls, no network). Skips cleanly when Postgres is unreachable —
point TEST_DATABASE_URL at a disposable instance to run it.

Covers the milestone's regression cases: duplicate logical-op rejection, operation
isolation, provider/model immutability after submit, no auto-switch/recall from
unknown, success/failure/timeout classification, crash-after-success & job-
completion-interrupted recovery, duplicate delivery / two-worker safety, stale
SUBMITTED sweep, unknown reconciliation, cross-tenant isolation, UsageEvent↔job
correlation, retention/deletion (CASCADE + SET NULL), and recovery without any
provider idempotency support.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from aicmo.db.session import SessionLocal
from aicmo.llm.idempotency import (
    generation_operation_scope,
    provider_idempotency_key,
)
from aicmo.modules.billing.models import UsageEvent
from aicmo.modules.generation import provider_ops as po
from aicmo.modules.generation.models import (
    POP_FAILED,
    POP_SUBMITTED,
    POP_SUCCEEDED,
    POP_UNKNOWN,
    ProviderOperation,
)


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(
    not _pg_reachable(), reason="needs real Postgres (TEST_DATABASE_URL)"
)


async def _seed_job(org, brand, user, job, tag) -> None:
    async with SessionLocal() as s:
        await s.execute(
            text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
            {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"},
        )
        await s.execute(
            text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
            {"i": org, "s": f"o{tag}", "n": "O", "o": user},
        )
        await s.execute(
            text(
                "INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                "VALUES (:i,:o,:s,:n,:u)"
            ),
            {"i": brand, "o": org, "s": f"b{tag}", "n": "B", "u": user},
        )
        await s.execute(
            text(
                "INSERT INTO generation_jobs "
                "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload) "
                "VALUES (:i,:o,:b,:u,'content','queued','{}'::jsonb)"
            ),
            {"i": job, "o": org, "b": brand, "u": user},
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


def _scope(s):
    return generation_operation_scope(
        str(s["job"]),
        organization_id=str(s["org"]),
        brand_id=str(s["brand"]),
        user_uuid=str(s["user"]),
    )


async def _get_op(job, operation) -> ProviderOperation | None:
    async with SessionLocal() as s:
        return await s.scalar(
            select(ProviderOperation).where(
                ProviderOperation.generation_job_id == job,
                ProviderOperation.operation == operation,
            )
        )


# ---------------------------------------------------------------------
#  Classification (pure) — Tests 6, 7
# ---------------------------------------------------------------------


def test_timeout_classified_unknown_not_failed():
    state, _ = po.classify_failure(TimeoutError("provider timed out"))
    assert state == POP_UNKNOWN
    state2, _ = po.classify_failure(ConnectionError("reset"))
    assert state2 == POP_UNKNOWN


def test_deterministic_error_classified_failed():
    state, code = po.classify_failure(ValueError("bad schema"))
    assert state == POP_FAILED and code == "ValueError"


# ---------------------------------------------------------------------
#  Happy path + isolation — Tests 2, 5
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_success_persists_and_operations_isolated(seeded):
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
            pass  # simulate a successful provider call
        async with po.record_provider_operation("image", provider="openai", model="openai:image"):
            pass
    llm = await _get_op(seeded["job"], "llm")
    img = await _get_op(seeded["job"], "image")
    assert llm.state == POP_SUCCEEDED and img.state == POP_SUCCEEDED
    assert llm.completed_at is not None
    assert llm.id != img.id  # two distinct logical operations in one job


# ---------------------------------------------------------------------
#  Failure + timeout outcome recording — Tests 6, 7
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_definitive_failure_recorded(seeded):
    with _scope(seeded):
        with pytest.raises(ValueError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                raise ValueError("deterministic refusal")
    op = await _get_op(seeded["job"], "llm")
    assert op.state == POP_FAILED and op.last_error_code == "ValueError"


@requires_pg
@pytest.mark.asyncio
async def test_ambiguous_timeout_recorded_unknown(seeded):
    with _scope(seeded):
        with pytest.raises(TimeoutError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                raise TimeoutError("ambiguous")
    op = await _get_op(seeded["job"], "llm")
    assert op.state == POP_UNKNOWN  # NOT failed — the request may have executed


# ---------------------------------------------------------------------
#  Duplicate logical op + crash/retry recovery — Tests 1, 8, 9, 10, 11, 13, 18
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_crash_after_success_blocks_recall(seeded):
    """Op SUCCEEDED but job completion interrupted → a retry must NOT re-call;
    it escalates to reconciliation_required (result not recoverable)."""
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
            pass  # succeeded
    # Retry (fresh scope, same job) — the executor would re-reach the provider.
    with _scope(seeded):
        with pytest.raises(po.ProviderOperationReconciliationRequired):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pytest.fail("provider must NOT be called on an already-succeeded op")
    op = await _get_op(seeded["job"], "llm")
    assert op.state == "reconciliation_required"


@requires_pg
@pytest.mark.asyncio
async def test_submitted_then_retry_marks_unknown_and_blocks(seeded):
    """Crash DURING the call leaves SUBMITTED → a retry marks it UNKNOWN and
    never recalls it."""
    with _scope(seeded):
        await po._begin(_ctx(seeded), "llm", "openai", "gpt-5.6", provider_idempotency_key("llm") or "k")
    op = await _get_op(seeded["job"], "llm")
    assert op.state == POP_SUBMITTED  # left mid-flight
    with _scope(seeded):
        with pytest.raises(po.ProviderOperationReconciliationRequired):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pytest.fail("must not recall an in-flight op")
    op2 = await _get_op(seeded["job"], "llm")
    assert op2.state == POP_UNKNOWN


@requires_pg
@pytest.mark.asyncio
async def test_provider_model_immutable_after_submit(seeded):
    """A routing change on retry cannot alter the submitted op's provider/model,
    and cannot fork a second paid logical operation (UNIQUE job,op)."""
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
            pass
    with _scope(seeded):
        with pytest.raises(po.ProviderOperationReconciliationRequired):
            async with po.record_provider_operation("llm", provider="anthropic", model="claude-x"):
                pass
    op = await _get_op(seeded["job"], "llm")
    assert op.provider == "openai" and op.model == "gpt-5.6"  # frozen
    # Still exactly ONE row for (job, 'llm').
    async with SessionLocal() as s:
        n = len(
            (
                await s.execute(
                    select(ProviderOperation).where(
                        ProviderOperation.generation_job_id == seeded["job"],
                        ProviderOperation.operation == "llm",
                    )
                )
            ).scalars().all()
        )
    assert n == 1


@requires_pg
@pytest.mark.asyncio
async def test_same_operation_twice_in_one_attempt_raises(seeded):
    """Two calls of the same operation label in ONE attempt is a programming
    error (guards against silent key sharing / unique collision)."""
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
            pass
        with pytest.raises(RuntimeError):
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pass


# ---------------------------------------------------------------------
#  Stale SUBMITTED sweep — Tests 12, 15
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_stale_submitted_swept_to_unknown(seeded):
    with _scope(seeded):
        await po._begin(_ctx(seeded), "llm", "openai", "gpt-5.6", "k-stale")
    # Age the row past the stale bound.
    async with SessionLocal() as s:
        await s.execute(
            text(
                "UPDATE provider_operations SET updated_at = now() - interval '2 hours' "
                "WHERE generation_job_id = :j"
            ),
            {"j": seeded["job"]},
        )
        await s.commit()
    async with SessionLocal() as s:
        swept = await po.sweep_stale_provider_operations(s)
    assert swept >= 1
    op = await _get_op(seeded["job"], "llm")
    assert op.state == POP_UNKNOWN and op.last_error_code == "stale_submitted_swept"


# ---------------------------------------------------------------------
#  Cross-tenant isolation — Test 14
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_keys_and_rows_isolated(seeded):
    other = {
        "org": uuid.uuid4(),
        "brand": uuid.uuid4(),
        "user": uuid.uuid4(),
        "job": uuid.uuid4(),
    }
    await _seed_job(other["org"], other["brand"], other["user"], other["job"], uuid.uuid4().hex[:8])
    try:
        with _scope(seeded):
            k1 = provider_idempotency_key("llm")
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pass
        with _scope(other):
            k2 = provider_idempotency_key("llm")
            async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
                pass
        assert k1 != k2  # distinct jobs → distinct keys (no cross-tenant collision)
        a = await _get_op(seeded["job"], "llm")
        b = await _get_op(other["job"], "llm")
        assert a.organization_id == seeded["org"] and b.organization_id == other["org"]
    finally:
        await _cleanup(other["org"], other["user"])


# ---------------------------------------------------------------------
#  UsageEvent correlation + retention/deletion — Tests 16, 17
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_usage_event_job_correlation_and_deletion(seeded):
    from aicmo.modules.billing import service as billing_service

    async with SessionLocal() as s:
        await billing_service.record_usage(
            s,
            organization_id=seeded["org"],
            kind="generation",
            brand_id=seeded["brand"],
            generation_job_id=seeded["job"],
        )
        await s.commit()
    # Also create a ledger op for this job.
    with _scope(seeded):
        async with po.record_provider_operation("llm", provider="openai", model="gpt-5.6"):
            pass

    async with SessionLocal() as s:
        ue = await s.scalar(
            select(UsageEvent).where(UsageEvent.generation_job_id == seeded["job"])
        )
        assert ue is not None  # exact charge↔job correlation persisted

    # Delete the job: provider_operations CASCADE away; usage_event survives with NULL.
    async with SessionLocal() as s:
        await s.execute(
            text("DELETE FROM generation_jobs WHERE id = :j"), {"j": seeded["job"]}
        )
        await s.commit()
    async with SessionLocal() as s:
        op = await s.scalar(
            select(ProviderOperation).where(
                ProviderOperation.generation_job_id == seeded["job"]
            )
        )
        assert op is None  # CASCADE removed the ledger history with the job
        ue = await s.scalar(
            select(UsageEvent).where(UsageEvent.organization_id == seeded["org"])
        )
        assert ue is not None and ue.generation_job_id is None  # usage preserved, SET NULL


# Helper: build a GenerationOpContext matching the active scope (for _begin calls).
def _ctx(s):
    from aicmo.llm.idempotency import GenerationOpContext

    return GenerationOpContext(
        job_id=str(s["job"]),
        organization_id=str(s["org"]),
        brand_id=str(s["brand"]),
        user_uuid=str(s["user"]),
    )
