"""Generation-job orchestration.

Postgres is the source of truth for status + results; ARQ/Redis is only the
transport. The request path validates + creates a ``queued`` job; the worker
claims it (durable ``running``), runs the registered executor for its ``kind``,
and commits the produced asset together with the job's ``completed`` state in a
single transaction. Failures are recorded durably and re-raised so ARQ applies a
bounded retry budget; a retry after a committed success is a no-op (exactly-once
for the consequential actions — the asset and any metered charge).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import HTTPException, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.llm.idempotency import generation_operation_scope
from aicmo.modules.generation.models import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    GenerationJob,
    ProviderOperation,
)
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

# A RUNNING job whose claim is older than this is treated as ABANDONED (its
# worker died): ARQ cancels any live attempt at the registered job_timeout, so a
# RUNNING row older than this bound cannot still be executing and is safe to
# reclaim. MUST stay >= the worker's job_timeout for run_generation_job
# (aicmo/queue/worker.py). A fresher RUNNING row means another worker holds it.
GENERATION_JOB_TIMEOUT_SECONDS = 120

# The stale-SWEEP bound (worker-death recovery). A RUNNING job untouched for this
# long is permanently abandoned: it is far past the job timeout AND past the
# window in which a restarting worker's atomic claim would have reclaimed it. The
# generous grace guarantees in-worker recovery always wins the race, so the
# sweeper only fires on jobs no live worker will ever finish.
GENERATION_STALE_SWEEP_GRACE_SECONDS = 600
GENERATION_STALE_SWEEP_SECONDS = (
    GENERATION_JOB_TIMEOUT_SECONDS + GENERATION_STALE_SWEEP_GRACE_SECONDS
)

# Queue-recovery (P0-4F.17E.1, F-1). A QUEUED job untouched this long is treated
# as needing a (re-)dispatch: the recovery sweeper re-enqueues it. The dispatch
# "lease" is a conditional bump of ``updated_at`` (an existing column — no schema
# change), which both serialises concurrent sweepers and paces re-dispatch
# (a job is re-leasable only once per grace window = a fixed, bounded backoff,
# consistent with the existing cron-based maintenance pattern).
GENERATION_DISPATCH_GRACE_SECONDS = 120
# A QUEUED job that cannot be dispatched within this window is escalated to FAILED
# (operator-visible) rather than left orphaned forever — a TIME-bounded cap that
# avoids a per-job dispatch-attempt counter column (see the report for the
# additive-column alternative).
GENERATION_DISPATCH_MAX_AGE_SECONDS = 3600
GENERATION_DISPATCH_BATCH = 50


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class GenerationResult:
    """What an executor returns on success."""

    content_id: uuid.UUID
    summary: dict[str, Any] | None = None


class TerminalGenerationError(Exception):
    """An executor failure that is DETERMINISTIC and user-facing, so retrying it
    would only repeat the same failure (and re-incur provider cost).

    ``execute_job`` records the job FAILED and RETURNS normally for this class —
    it does NOT re-raise — so ARQ does not retry it (the provider/LLM is called
    exactly once). Ordinary exceptions keep the existing behaviour: recorded
    FAILED and re-raised so ARQ applies its bounded retry budget. Executors that
    do not raise this class are therefore completely unaffected.
    """


# kind -> async executor(session, tenant, request_payload) -> GenerationResult.
# The executor adds its writes to ``session`` and MUST NOT commit — execute_job
# commits the asset + the job's completion atomically.
Executor = Callable[[AsyncSession, TenantContext, dict], Awaitable[GenerationResult]]
_EXECUTORS: dict[str, Executor] = {}


def register_executor(kind: str, fn: Executor) -> None:
    _EXECUTORS[kind] = fn


def has_executor(kind: str) -> bool:
    return kind in _EXECUTORS


# ---------------------------------------------------------------------
#  Request-path: create + fetch
# ---------------------------------------------------------------------


async def _active_job_for_key(
    session: AsyncSession, *, brand_id: uuid.UUID, key: str
) -> GenerationJob | None:
    return await session.scalar(
        select(GenerationJob).where(
            GenerationJob.brand_id == brand_id,
            GenerationJob.idempotency_key == key,
            GenerationJob.status.in_((STATUS_QUEUED, STATUS_RUNNING)),
        )
    )


async def create_job(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    kind: str,
    request_payload: dict,
    idempotency_key: str | None = None,
) -> tuple[GenerationJob, bool]:
    """Create a queued job, or reuse the live one for the same idempotency key.

    Returns ``(job, reused)``. Actor identity is taken from the server-resolved
    ``tenant`` — never from client input. Caller commits.
    """
    if idempotency_key:
        existing = await _active_job_for_key(session, brand_id=tenant.brand_id, key=idempotency_key)
        if existing is not None:
            return existing, True

    job = GenerationJob(
        id=uuid.uuid4(),
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id,
        created_by_user_id=tenant.user_uuid,
        member_id=tenant.member_id,
        kind=kind,
        status=STATUS_QUEUED,
        idempotency_key=idempotency_key,
        request_payload=request_payload,
    )
    try:
        async with session.begin_nested():  # SAVEPOINT — survives the race cleanly
            session.add(job)
            await session.flush()
    except IntegrityError:
        # A concurrent submit with the same key won the unique index. Reuse it.
        if idempotency_key:
            existing = await _active_job_for_key(
                session, brand_id=tenant.brand_id, key=idempotency_key
            )
            if existing is not None:
                return existing, True
        raise
    return job, False


async def get_job(
    session: AsyncSession, *, tenant: TenantContext, job_id: uuid.UUID
) -> GenerationJob:
    """Tenant-scoped status read. 404 for another tenant's job (IDOR-safe)."""
    job = await session.get(GenerationJob, job_id)
    if job is None or job.brand_id != tenant.brand_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Generation job not found.")
    return job


async def mark_enqueue_failed(session: AsyncSession, *, job_id: uuid.UUID) -> None:
    """Compensate a job that was created but could not be enqueued, so it is
    never left orphaned in ``queued``. Caller commits."""
    job = await session.get(GenerationJob, job_id)
    if job is not None and job.status == STATUS_QUEUED:
        job.status = STATUS_FAILED
        job.error_category = "enqueue_failed"
        job.error_message = "Could not enqueue the job — the queue was unavailable."
        job.finished_at = _utcnow()


# ---------------------------------------------------------------------
#  Worker-path: execute (idempotent, crash-recoverable)
# ---------------------------------------------------------------------


async def _mark_failed_isolated(
    job_id: uuid.UUID,
    *,
    category: str,
    message: str,
    organization_id: uuid.UUID | None = None,
) -> None:
    """Persist a FAILED status in its OWN transaction so it survives the
    generation transaction's rollback. Never clobbers a completed job.

    P0-4F.17D (F-8): runs under the job's AUTHORIZED org RLS context when the
    caller supplies it (no-op when DB_RLS_ENABLED is off; generation_jobs is not
    in the RLS policy set, so this is defense-in-depth + forward-compatibility,
    never a broad bypass)."""
    from aicmo.db import rls as _rls
    from aicmo.db.session import SessionLocal

    try:
        async with SessionLocal() as s:
            if organization_id is not None:
                await _rls.set_org_context(s, organization_id=organization_id)
            job = await s.get(GenerationJob, job_id)
            if job is None or job.status == STATUS_COMPLETED:
                return
            job.status = STATUS_FAILED
            job.error_category = (category or "error")[:64]
            job.error_message = (message or "")[:1000]
            job.finished_at = _utcnow()
            await s.commit()
    except Exception:
        log.warning("generation.mark_failed_failed", job_id=str(job_id))


async def _claim(session: AsyncSession, *, job_id: uuid.UUID, now: datetime) -> bool:
    """Atomically transition a job to RUNNING, if it is claimable.

    Claimable = NOT completed AND (not running, no claim timestamp, or running
    since before the stale cutoff). Exactly one caller wins per live attempt:
    under READ COMMITTED a concurrent claimant blocks on the row lock, then
    re-evaluates the WHERE against the just-committed RUNNING row and loses. A
    stale running row (abandoned worker) is reclaimed. Returns True iff we won.
    """
    stale_cutoff = now - timedelta(seconds=GENERATION_JOB_TIMEOUT_SECONDS)
    stmt = (
        update(GenerationJob)
        .where(
            GenerationJob.id == job_id,
            GenerationJob.status != STATUS_COMPLETED,
            or_(
                GenerationJob.status != STATUS_RUNNING,
                GenerationJob.started_at.is_(None),
                GenerationJob.started_at <= stale_cutoff,
            ),
        )
        .values(
            status=STATUS_RUNNING,
            started_at=now,
            attempt_count=GenerationJob.attempt_count + 1,
            error_category=None,
            error_message=None,
        )
        .returning(GenerationJob.id)
    )
    won = (await session.execute(stmt)).first() is not None
    await session.commit()
    return won


async def execute_job(session: AsyncSession, *, tenant: TenantContext, job_id: uuid.UUID) -> dict:
    """Run one generation job under restored tenant scope.

    Delivery semantics: ARQ delivers at-least-once (retries + re-delivery on a
    dead worker). This runner makes the EFFECTS idempotent, so retries /
    restarts / re-delivery never create a duplicate asset or a duplicate charge:
      * an atomic claim (``_claim``) admits exactly one live execution and
        reclaims only ABANDONED (stale) running jobs;
      * the asset + its metered charge + the job's completion commit in ONE
        transaction (all-or-nothing);
      * a crash before that commit persists nothing and is re-run cleanly;
      * a completed job short-circuits (no re-generate, no re-charge).
    Effectively-once EFFECTS under at-least-once delivery — not a literal
    exactly-once execution guarantee.
    """
    job = await session.get(GenerationJob, job_id)
    if job is None:
        log.warning("generation.job_missing", job_id=str(job_id))
        return {"status": "missing"}

    # Defense in depth: the restored envelope MUST own this job.
    if job.organization_id != tenant.organization_id or job.brand_id != tenant.brand_id:
        log.warning("generation.job_tenant_mismatch", job_id=str(job_id))
        return {"status": "tenant_mismatch"}

    # Fast path: a retry after a committed success is a no-op (the atomic claim
    # below enforces this too — this just avoids a pointless write).
    if job.status == STATUS_COMPLETED and job.result_content_id is not None:
        return {"status": "already_completed", "content_id": str(job.result_content_id)}

    executor = _EXECUTORS.get(job.kind)
    if executor is None:
        await _mark_failed_isolated(
            job_id,
            category="no_executor",
            message=f"No executor for kind={job.kind!r}",
            organization_id=tenant.organization_id,
        )
        return {"status": STATUS_FAILED, "reason": "no_executor"}

    # Atomic claim — makes single-execution DB-ENFORCED, not merely a
    # consequence of ARQ's at-least-once / single-delivery behavior.
    started = _utcnow()
    if not await _claim(session, job_id=job_id, now=started):
        await session.refresh(job)
        if job.status == STATUS_COMPLETED and job.result_content_id is not None:
            return {"status": "already_completed", "content_id": str(job.result_content_id)}
        # A FRESH running row — another worker owns this job right now. Never
        # double-run; let that worker finish.
        log.info("generation.job_already_running", job_id=str(job_id))
        return {"status": "skipped_in_progress"}
    await session.refresh(job)  # reload the row the atomic UPDATE just changed
    # Capture scalars needed AFTER a rollback now: session.rollback() expires the
    # ORM instance, and reading job.kind afterwards would trigger an (illegal)
    # async lazy-load (MissingGreenlet) from inside the except handler.
    job_kind = job.kind
    job_payload = job.request_payload

    try:
        # P0-4F.17A/C: bind the job's durable identity for the executor run.
        # 17A: a stable provider idempotency key (duplicate-request protection,
        # not exactly-once). 17C: the tenant identity the durable
        # provider_operations ledger writes at the provider-call boundary, so a
        # crash in the provider-success→commit window is recoverable WITHOUT
        # silently re-invoking a paid provider. No-op outside this scope.
        with generation_operation_scope(
            str(job_id),
            organization_id=str(tenant.organization_id),
            brand_id=str(tenant.brand_id),
            user_uuid=str(tenant.user_uuid),
        ):
            result = await executor(session, tenant, job_payload)
    except TerminalGenerationError as exc:
        # Deterministic, user-facing failure — recording FAILED and returning
        # (no re-raise) means ARQ does NOT retry, so the provider ran exactly
        # once. Partial work is rolled back first, same as the retryable path.
        await session.rollback()
        await _mark_failed_isolated(
            job_id,
            category=type(exc).__name__,
            message=str(exc),
            organization_id=tenant.organization_id,
        )
        log.warning("generation.job_failed_terminal", job_id=str(job_id), kind=job_kind)
        return {"status": STATUS_FAILED, "reason": "terminal", "category": type(exc).__name__}
    except Exception as exc:
        await session.rollback()  # drop any partial generation
        await _mark_failed_isolated(
            job_id,
            category=type(exc).__name__,
            message=str(exc),
            organization_id=tenant.organization_id,
        )
        log.warning("generation.job_failed", job_id=str(job_id), kind=job_kind)
        raise  # ARQ applies the bounded retry budget

    # Atomic: the produced asset + the job's completion commit together.
    job = await session.get(GenerationJob, job_id)
    if job is None:  # pragma: no cover - defensive
        return {"status": "missing"}
    job.status = STATUS_COMPLETED
    job.result_content_id = result.content_id
    job.result_summary = result.summary
    finished = _utcnow()
    job.finished_at = finished
    job.duration_ms = int((finished - started).total_seconds() * 1000)
    # P0-4F.17E.3: settle the quota reservation atomically with the asset + the
    # single UsageEvent + completion (no-op when enforcement is off / no
    # reservation) so committed usage is counted exactly once.
    from aicmo.modules.billing.reservation import settle_reservation

    await settle_reservation(session, generation_job_id=job_id)
    await session.commit()
    log.info("generation.job_completed", job_id=str(job_id), kind=job.kind)
    return {"status": STATUS_COMPLETED, "content_id": str(result.content_id)}


async def sweep_abandoned_jobs(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Fail jobs stuck RUNNING past the stale-sweep bound — worker-death recovery
    for the case where NO worker ever restarts to reclaim them.

    ONE atomic conditional UPDATE. It only transitions RUNNING rows whose claim
    is older than GENERATION_STALE_SWEEP_SECONDS → it never touches completed,
    queued or already-failed jobs, and never a fresh/active run (whose started_at
    is recent). It only writes job STATUS + a bounded, non-sensitive reason —
    never runs an executor — so it cannot create content or billing, and it
    preserves tenant isolation (status-only; no tenant data is read or written).

    Recovery vs permanent-fail: a worker that (re)starts within the sweep window
    reclaims the job via the atomic claim (``_claim``), refreshing started_at, so
    the sweeper never sees it — recovery always wins. Only a job no worker has
    touched for the full window is marked ``failed`` (``abandoned``). If a worker
    somehow reclaims a just-swept job, ``_claim`` (``status != running``) lets it
    run and complete exactly once — the sweep never blocks or duplicates work.

    P0-4F.17D (F-8): runs PER-ORGANIZATION under that org's AUTHORIZED RLS
    context (``set_org_context``) rather than one unscoped cross-tenant UPDATE —
    no broad bypass. ``generation_jobs`` is an operational table NOT in the RLS
    policy set, so enumerating orgs with stale jobs needs no bypass; the per-org
    context is set for forward-compatibility + isolation consistency. Returns the
    number of jobs swept.
    """
    from aicmo.db import rls as _rls

    at = now or _utcnow()
    cutoff = at - timedelta(seconds=GENERATION_STALE_SWEEP_SECONDS)
    org_ids = (
        await session.execute(
            select(GenerationJob.organization_id)
            .where(
                GenerationJob.status == STATUS_RUNNING,
                GenerationJob.started_at.is_not(None),
                GenerationJob.started_at <= cutoff,
            )
            .distinct()
        )
    ).scalars().all()

    swept = 0
    for org_id in org_ids:
        await _rls.set_org_context(session, organization_id=org_id)
        res = await session.execute(
            update(GenerationJob)
            .where(
                GenerationJob.organization_id == org_id,
                GenerationJob.status == STATUS_RUNNING,
                GenerationJob.started_at.is_not(None),
                GenerationJob.started_at <= cutoff,
            )
            .values(
                status=STATUS_FAILED,
                error_category="abandoned",
                error_message=(
                    "Worker did not complete this job in time; marked abandoned "
                    "by the stale-job sweeper."
                ),
                finished_at=at,
            )
            .returning(GenerationJob.id)
        )
        swept += len(res.fetchall())
    await session.commit()
    if swept:
        log.warning("generation.swept_abandoned_jobs", count=swept)
    return swept


# ---------------------------------------------------------------------
#  Queue dispatch + recovery (P0-4F.17E.1 — resolves F-1)
# ---------------------------------------------------------------------


async def safe_enqueue(pool, *, job_id: uuid.UUID, tenant: TenantContext) -> bool:
    """Hand a generation job to the ARQ transport, catching EVERY failure.

    Returns True only on a confirmed enqueue; False on any exception (e.g. a
    Redis outage) OR a ``None`` return (jobs disabled / no pool / transport-level
    dedup). The deterministic ``_job_id`` makes a retried enqueue idempotent, so a
    duplicate message can never double-run the job (the atomic claim + the
    provider-operation ledger are the final authorities). Callers that get False
    compensate (fail fast) AND rely on ``recover_orphaned_queued_jobs`` to
    re-dispatch anything left QUEUED by a crash or a lost Redis message."""
    from aicmo.queue.enqueue import enqueue_tenant_job

    try:
        enq = await enqueue_tenant_job(
            pool, "run_generation_job", str(job_id), tenant=tenant, _job_id=f"gen:{job_id}"
        )
    except Exception as e:  # never propagate a transport error to the caller
        log.warning("generation.enqueue_failed", job_id=str(job_id), error=str(e)[:200])
        return False
    if enq is None:
        log.info("generation.enqueue_unavailable", job_id=str(job_id))
        return False
    return True


def _tenant_from_job(
    *,
    organization_id: uuid.UUID,
    brand_id: uuid.UUID,
    user_id: uuid.UUID,
    member_id: uuid.UUID | None,
) -> TenantContext:
    """Reconstruct the job's server-authored tenant scope for a re-dispatch — the
    SAME identity captured at submit (never client-supplied). Permissions are
    empty: the submit already authorized the job; the envelope only restores
    isolation scope (identical to the existing learning-cron re-enqueue pattern)."""
    return TenantContext(
        user_id=str(user_id),
        user_uuid=user_id,
        organization_id=organization_id,
        brand_id=brand_id,
        member_id=member_id or user_id,
        role_slugs=frozenset(),
        permissions=frozenset(),
    )


async def recover_orphaned_queued_jobs(
    session: AsyncSession,
    *,
    pool,
    now: datetime | None = None,
    batch: int = GENERATION_DISPATCH_BATCH,
) -> dict[str, int]:
    """Re-dispatch (or escalate) generation jobs stuck QUEUED with no live queue
    message — the F-1 recovery path. PostgreSQL is the source of truth; this makes
    a QUEUED job discoverable and re-dispatchable even when Redis lost its message
    or the API crashed between the job commit and the enqueue.

    Safety:
      * BOUNDED batch, per-organization AUTHORIZED RLS context (no broad bypass).
      * A conditional ``updated_at`` bump is the dispatch LEASE — exactly one
        sweeper wins per grace window (serialises concurrent sweepers) and paces
        re-dispatch. Committed BEFORE the Redis call (no txn held open over it).
      * Re-enqueue is idempotent (deterministic ``_job_id``); the atomic worker
        claim + the provider-operation ledger prevent any duplicate execution,
        provider operation, or internal charge.
      * Provider-operation guard: a QUEUED job that already has ANY provider
        operation is anomalous (ops are created only during execution) → it is
        NOT re-dispatched; it is escalated for reconciliation, so recovery can
        never trigger a second paid provider request.
      * A job QUEUED past the max-age window is escalated to FAILED
        (``dispatch_exhausted``) rather than retried forever.
    """
    from aicmo.db import rls as _rls

    at = now or _utcnow()
    lease_cutoff = at - timedelta(seconds=GENERATION_DISPATCH_GRACE_SECONDS)
    max_age_cutoff = at - timedelta(seconds=GENERATION_DISPATCH_MAX_AGE_SECONDS)

    candidates = (
        await session.execute(
            select(
                GenerationJob.id,
                GenerationJob.organization_id,
                GenerationJob.brand_id,
                GenerationJob.created_by_user_id,
                GenerationJob.member_id,
                GenerationJob.created_at,
            )
            .where(GenerationJob.status == STATUS_QUEUED, GenerationJob.updated_at <= lease_cutoff)
            .order_by(GenerationJob.updated_at.asc())
            .limit(max(1, batch))
        )
    ).all()

    stats = {
        "candidates": len(candidates),
        "leased": 0,
        "recovered": 0,
        "escalated_failed": 0,
        "blocked_provider_op": 0,
    }

    for c in candidates:
        await _rls.set_org_context(session, organization_id=c.organization_id)

        # Escalate a job that has been QUEUED too long (bounded, not forever).
        if c.created_at <= max_age_cutoff:
            r = await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == c.id, GenerationJob.status == STATUS_QUEUED)
                .values(
                    status=STATUS_FAILED,
                    error_category="dispatch_exhausted",
                    error_message="Queued job could not be dispatched within the recovery window.",
                    finished_at=at,
                )
                .returning(GenerationJob.id)
            )
            await session.commit()
            if r.first() is not None:
                stats["escalated_failed"] += 1
            continue

        # Provider-operation guard: a QUEUED job should have NO provider op.
        has_op = await session.scalar(
            select(ProviderOperation.id).where(ProviderOperation.generation_job_id == c.id).limit(1)
        )
        if has_op is not None:
            r = await session.execute(
                update(GenerationJob)
                .where(GenerationJob.id == c.id, GenerationJob.status == STATUS_QUEUED)
                .values(
                    status=STATUS_FAILED,
                    error_category="dispatch_blocked_provider_op",
                    error_message=(
                        "Queued job has an existing provider operation; surfaced for "
                        "reconciliation instead of re-dispatch."
                    ),
                    finished_at=at,
                )
                .returning(GenerationJob.id)
            )
            await session.commit()
            if r.first() is not None:
                stats["blocked_provider_op"] += 1
            continue

        # Atomic dispatch lease — only one sweeper wins per grace window.
        r = await session.execute(
            update(GenerationJob)
            .where(
                GenerationJob.id == c.id,
                GenerationJob.status == STATUS_QUEUED,
                GenerationJob.updated_at <= lease_cutoff,
            )
            .values(updated_at=at)
            .returning(GenerationJob.id)
        )
        won = r.first() is not None
        await session.commit()  # release the row BEFORE the (slow) Redis call
        if not won:
            continue  # a concurrent sweeper won, or the job changed state
        stats["leased"] += 1

        tenant = _tenant_from_job(
            organization_id=c.organization_id,
            brand_id=c.brand_id,
            user_id=c.created_by_user_id,
            member_id=c.member_id,
        )
        if await safe_enqueue(pool, job_id=c.id, tenant=tenant):
            stats["recovered"] += 1

    if stats["leased"] or stats["escalated_failed"] or stats["blocked_provider_op"]:
        log.warning("generation.queue_recovery", **stats)
    return stats


async def queue_recovery_summary(
    session: AsyncSession, *, organization_id: uuid.UUID | None = None, now: datetime | None = None
) -> dict[str, int]:
    """Read-only queue-recovery observability (tenant-scoped when an org is given,
    else system-wide for a trusted operator). Counts only — no payloads."""
    at = now or _utcnow()
    lease_cutoff = at - timedelta(seconds=GENERATION_DISPATCH_GRACE_SECONDS)
    max_age_cutoff = at - timedelta(seconds=GENERATION_DISPATCH_MAX_AGE_SECONDS)
    base = [GenerationJob.status == STATUS_QUEUED]
    if organization_id is not None:
        base.append(GenerationJob.organization_id == organization_id)

    async def _count(*extra) -> int:
        return int(
            (await session.execute(select(func.count()).select_from(GenerationJob).where(*base, *extra))).scalar_one()
        )

    queued_total = await _count()
    eligible = await _count(GenerationJob.updated_at <= lease_cutoff, GenerationJob.created_at > max_age_cutoff)
    waiting_backoff = await _count(GenerationJob.updated_at > lease_cutoff)
    escalatable = await _count(GenerationJob.created_at <= max_age_cutoff)
    return {
        "queued_total": queued_total,
        "eligible_for_dispatch": eligible,
        "waiting_backoff": waiting_backoff,
        "escalatable": escalatable,
    }
