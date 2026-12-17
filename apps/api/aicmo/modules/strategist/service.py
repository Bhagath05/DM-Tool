"""Marketing-strategist service.

`generate_strategy` is the pure, testable core (profile → LLM → strategy).
`run_strategy` is the background task that persists the result. Reads are
brand-scoped (tenant isolation) and ordered newest-first.
"""

from __future__ import annotations

import uuid

import structlog
from fastapi import HTTPException, status
from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import SessionLocal
from aicmo.llm import get_llm_router
from aicmo.llm.providers.base import LLMMessage
from aicmo.modules.generation.models import ACTIVE_STATUSES, GenerationJob
from aicmo.modules.generation.service import create_job
from aicmo.modules.onboarding import service as onboarding_service
from aicmo.modules.onboarding.schemas import BusinessProfileResponse
from aicmo.modules.strategist import prompts
from aicmo.modules.strategist.models import MarketingStrategyRecord
from aicmo.modules.strategist.schemas import (
    MarketingStrategy,
    MarketingStrategyList,
    MarketingStrategyResponse,
)
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

# The generation-job kind for strategist work. Defined here (the domain owner) so
# the executor and router import it without a circular dependency.
STRATEGY_JOB_KIND = "strategy"


class StrategyJobConflictError(Exception):
    """A strategy generation is already active for this brand under a *different*
    request — the approved one-active-per-brand policy. The router maps it to a
    409 and NO orphan pending record is created."""


async def generate_strategy(
    profile: BusinessProfileResponse,
    learning_block: str = "",
    goals_block: str = "",
    belief_block: str = "",
    economics_block: str = "",
) -> MarketingStrategy:
    """Pure of the DB so it can be unit-tested with a mocked LLM router.

    `learning_block` (Module 6) injects learned lessons; `goals_block` (4.3)
    injects the brand's active goals; `belief_block` (Phase 7.15) injects the
    brand's evidence-graded beliefs; `economics_block` (Phase 7.20 Stage 3b.2)
    injects the canonical, provenance-tagged Business Economics facet so the
    strategy is grounded in the business's real financial reality."""
    router = get_llm_router()
    result = await router.generate(
        response_schema=MarketingStrategy,
        system=prompts.SYSTEM_PROMPT,
        messages=[
            LLMMessage(
                role="user",
                content=prompts.build_strategy_prompt(
                    profile, learning_block, goals_block, belief_block, economics_block
                ),
            ),
        ],
        task="strategy_reasoning",
        max_tokens=4096,
    )
    return result.data


async def create_pending(
    session: AsyncSession, *, tenant: TenantContext
) -> MarketingStrategyRecord:
    row = MarketingStrategyRecord(
        id=uuid.uuid4(),
        user_id=tenant.user_id,
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id,
        status="pending",
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


# ---------------------------------------------------------------------
#  P0-2E — worker-path: validate, atomic submit (one-active-per-brand),
#  execute (recompute context + generate + persist), reconcile.
# ---------------------------------------------------------------------


async def validate_generation_request(
    session: AsyncSession, *, tenant: TenantContext
) -> None:
    """Request-path pre-enqueue check: the brand must have a business profile.
    Strategist has NO quota/metering (preserved), so this is the only gate — it
    fails fast with the same 409 the endpoint always returned."""
    profile_row = await onboarding_service.get_profile_or_none(session, tenant.brand_id)
    if profile_row is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Complete your business profile before generating a strategy.",
        )


async def _active_strategy_job(
    session: AsyncSession, *, brand_id: uuid.UUID
) -> GenerationJob | None:
    """The brand's current in-flight (queued|running) strategy job, if any."""
    return await session.scalar(
        select(GenerationJob)
        .where(
            GenerationJob.brand_id == brand_id,
            GenerationJob.kind == STRATEGY_JOB_KIND,
            GenerationJob.status.in_(ACTIVE_STATUSES),
        )
        .order_by(desc(GenerationJob.created_at))
        .limit(1)
    )


async def submit_strategy_job(
    session: AsyncSession, *, tenant: TenantContext, idempotency_key: str | None
) -> tuple[GenerationJob, MarketingStrategyRecord, bool]:
    """Atomically enforce one active strategy job per brand, then create a
    ``pending`` record + a ``queued`` job referencing it. Returns
    ``(job, record, reused)`` and commits.

    Policy:
      * Same ``X-Idempotency-Key`` as the active job → **reuse** that job and its
        record (no duplicate).
      * A different/absent key while a job is active → raise ``StrategyJobConflictError``
        (HTTP 409) and create NO orphan pending record.
      * No active job → create the pending record and the queued job in ONE
        transaction (atomic); the job's ``request_payload`` carries the record id.

    Concurrency: a per-brand transaction advisory lock serialises concurrent
    submits so the check-then-create is atomic WITHOUT a schema change (released
    when this transaction commits/rolls back).
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"strategy_active:{tenant.brand_id}"},
    )
    active = await _active_strategy_job(session, brand_id=tenant.brand_id)
    if active is not None:
        payload = active.request_payload or {}
        rec_id = payload.get("record_id")
        if idempotency_key and active.idempotency_key == idempotency_key and rec_id:
            record = await session.get(MarketingStrategyRecord, uuid.UUID(str(rec_id)))
            if record is not None:
                return active, record, True
        raise StrategyJobConflictError()

    record = MarketingStrategyRecord(
        id=uuid.uuid4(),
        user_id=tenant.user_id,
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id,
        status="pending",
    )
    session.add(record)
    job, _reused = await create_job(
        session,
        tenant=tenant,
        kind=STRATEGY_JOB_KIND,
        request_payload={"record_id": str(record.id)},
        idempotency_key=idempotency_key,
    )
    await session.commit()
    await session.refresh(record)
    await session.refresh(job)
    return job, record, False


async def _resolve_strategy_context(
    session: AsyncSession, tenant: TenantContext
) -> tuple[BusinessProfileResponse, str, str, str, object, str]:
    """Recompute, in the worker, the exact grounding + context the request path
    used before P0-2E: profile, learned lessons (Module 6), active goals (4.3),
    evidence-graded beliefs + provenance (7.15) and Business Economics (7.20).
    Returns ``(profile, learning_block, goals_block, belief_block, evidence,
    economics_block)``. Imports are local to mirror the router and avoid cycles."""
    from aicmo.modules.learning import feedback as learning_feedback
    from aicmo.modules.operations import goals as ops_goals
    from aicmo.modules.strategist import grounding

    profile_row = await onboarding_service.get_profile_or_none(session, tenant.brand_id)
    if profile_row is None:
        raise RuntimeError("business profile missing at execution time")
    profile = BusinessProfileResponse.model_validate(profile_row)
    learning_block = await learning_feedback.learning_context_block(
        session, brand_id=tenant.brand_id, module="strategy"
    )
    goals_block = await ops_goals.active_goals_context(session, brand_id=tenant.brand_id)
    belief_block, evidence = await grounding.resolve_strategy_evidence(session, tenant=tenant)
    economics_block = await grounding.resolve_strategy_economics(session, tenant=tenant)
    return profile, learning_block, goals_block, belief_block, evidence, economics_block


async def execute_strategy_generation(
    session: AsyncSession, *, tenant: TenantContext, payload: dict
) -> uuid.UUID:
    """Worker-path body (P0-2E): recompute context, run the single LLM call and
    persist the result onto the pre-created ``pending`` record.

    Does NOT commit on success — the generation-job runner commits the record
    update together with the job's completion atomically. On LLM failure the
    record is marked ``failed`` in an ISOLATED transaction (so it survives the
    runner's rollback) and the error is re-raised so the job is marked failed
    too. ``evidence_grounding`` is persisted on BOTH paths (unchanged behavior).
    Returns the strategy record id (→ the job's ``result_content_id``)."""
    record_id = uuid.UUID(str(payload["record_id"]))
    (
        profile,
        learning_block,
        goals_block,
        belief_block,
        evidence,
        economics_block,
    ) = await _resolve_strategy_context(session, tenant)
    evidence_grounding = evidence.model_dump(mode="json")
    try:
        strategy = await generate_strategy(
            profile, learning_block, goals_block, belief_block, economics_block
        )
    except Exception as e:
        # Persist the failure on the record in its OWN transaction (survives the
        # runner's rollback), then re-raise so the job is marked failed as well.
        # P0-4F.17D (F-8): under the job's AUTHORIZED org RLS context.
        from aicmo.db import rls as _rls

        async with SessionLocal() as s2:
            await _rls.set_org_context(s2, organization_id=tenant.organization_id)
            await _finish(
                s2, str(record_id), status="failed", payload=None,
                error=str(e)[:1000], evidence_grounding=evidence_grounding,
            )
        raise
    await _finish(
        session, str(record_id), status="completed", payload=strategy.model_dump(),
        error=None, evidence_grounding=evidence_grounding, commit=False,
    )
    return record_id


async def reconcile_abandoned_strategies(session: AsyncSession) -> int:
    """Record-level backstop to the generic job sweeper: when a strategy
    generation job has reached a terminal ``failed`` state (timeout / worker
    death / stale sweep) but its record is still ``pending``, mark the record
    ``failed``. Keyed on the job's ``request_payload.record_id``.

    Status-only, best-effort — never runs an LLM or touches billing. Idempotent
    (a record already ``failed`` is not matched). Returns the number of records
    reconciled.

    P0-4F.17D (F-8): runs PER-ORGANIZATION under that org's AUTHORIZED RLS context
    (no broad bypass). ``marketing_strategies``/``generation_jobs`` are
    operational tables NOT in the RLS policy set, so enumerating affected orgs
    needs no bypass; the per-org context is set for isolation consistency."""
    from aicmo.db import rls as _rls

    org_ids = (
        await session.execute(
            text(
                """
                SELECT DISTINCT m.organization_id
                  FROM marketing_strategies m
                  JOIN generation_jobs j
                    ON j.kind = 'strategy'
                   AND j.status = 'failed'
                   AND (j.request_payload ->> 'record_id')::uuid = m.id
                 WHERE m.status = 'pending'
                """
            )
        )
    ).scalars().all()

    reconciled = 0
    for org_id in org_ids:
        await _rls.set_org_context(session, organization_id=org_id)
        res = await session.execute(
            text(
                """
                UPDATE marketing_strategies m
                   SET status = 'failed',
                       error = COALESCE(
                           m.error,
                           'Generation did not complete — the job failed or was abandoned.'
                       )
                  FROM generation_jobs j
                 WHERE j.kind = 'strategy'
                   AND j.status = 'failed'
                   AND (j.request_payload ->> 'record_id')::uuid = m.id
                   AND m.status = 'pending'
                   AND m.organization_id = :org
                """
            ),
            {"org": str(org_id)},
        )
        reconciled += res.rowcount or 0
    await session.commit()
    return reconciled


async def latest(
    session: AsyncSession, *, brand_id: uuid.UUID
) -> MarketingStrategyRecord | None:
    stmt = (
        select(MarketingStrategyRecord)
        .where(MarketingStrategyRecord.brand_id == brand_id)
        .order_by(desc(MarketingStrategyRecord.created_at))
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_strategies(
    session: AsyncSession, *, brand_id: uuid.UUID, limit: int = 20
) -> MarketingStrategyList:
    stmt = (
        select(MarketingStrategyRecord)
        .where(MarketingStrategyRecord.brand_id == brand_id)
        .order_by(desc(MarketingStrategyRecord.created_at))
        .limit(min(max(limit, 1), 50))
    )
    rows = (await session.execute(stmt)).scalars().all()
    return MarketingStrategyList(
        items=[MarketingStrategyResponse.model_validate(r) for r in rows]
    )


async def run_strategy(
    record_id: str,
    snapshot: BusinessProfileResponse,
    learning_block: str = "",
    goals_block: str = "",
    belief_block: str = "",
    evidence_grounding: dict | None = None,
    economics_block: str = "",
) -> None:
    """Background task — generate then persist. Never raises (worker safety);
    a failure is recorded on the row so the UI can surface + retry.

    ``evidence_grounding`` is the server-computed provenance (which beliefs
    grounded the strategy, or INSUFFICIENT_EVIDENCE) and is persisted on both
    success and failure so the record always explains its evidence basis.
    ``economics_block`` (Phase 7.20 Stage 3b.2) is the read-only Business
    Economics prompt block resolved on the request path."""
    try:
        strategy = await generate_strategy(
            snapshot, learning_block, goals_block, belief_block, economics_block
        )
    except Exception as e:
        log.warning("strategist.generate.failed", error=str(e)[:200])
        async with SessionLocal() as session:
            await _finish(
                session, record_id, status="failed", payload=None, error=str(e)[:1000],
                evidence_grounding=evidence_grounding,
            )
        return
    async with SessionLocal() as session:
        await _finish(
            session, record_id, status="completed", payload=strategy.model_dump(), error=None,
            evidence_grounding=evidence_grounding,
        )


async def _finish(
    session: AsyncSession,
    record_id: str,
    *,
    status: str,
    payload: dict | None,
    error: str | None,
    evidence_grounding: dict | None = None,
    commit: bool = True,
) -> None:
    row = await session.get(MarketingStrategyRecord, uuid.UUID(str(record_id)))
    if row is None:
        return
    row.status = status
    row.strategy = payload
    row.error = error
    if evidence_grounding is not None:
        row.evidence_grounding = evidence_grounding
    # ``commit=False`` lets the generation-job runner commit the record update
    # together with the job's completion in ONE transaction (worker path). The
    # legacy ``run_strategy`` path (and the isolated failure path) commit here.
    if commit:
        await session.commit()
