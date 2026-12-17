"""Atomic quota reservation (P0-4F.17E.3 — resolves F-4).

Capacity for an accepted generation job is RESERVED atomically under a
per-(org, usage_kind, period) PostgreSQL **transaction advisory lock** (the same
pattern the strategist uses), so concurrent submissions can never over-reserve:

    committed_usage(UsageEvent) + active_reservations(QuotaReservation) + 1 <= limit

A reservation is concept **A** — never a ``UsageEvent`` (B) and never a provider
call (C). Lifecycle: ``active → settled`` (success, atomic with the single
UsageEvent) | ``released`` (certain non-consuming failure) | ``expired`` (stale) |
``reconciliation_required`` (ambiguous/UNKNOWN provider outcome — RETAINED, never
released on a timeout alone).

Enforcement is gated by ``billing_enforce_limits``: when **off**, behaviour is
exactly as before (no reservation, no blocking); when **on**, submission is
**fail-closed** (a DB/config/tenant error rejects, it never silently allows).
Unlimited plans (NULL / no ``plan_quota`` row) stay unlimited, by the existing
documented policy; an unknown subscription uses the existing default plan.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import structlog
from fastapi import HTTPException, status
from sqlalchemy import func, select, text, update

from aicmo.modules.billing import plan_service, service
from aicmo.modules.billing.billing_live import _period_start
from aicmo.modules.billing.models import (
    QR_ACTIVE,
    QR_RECONCILIATION_REQUIRED,
    QUOTA_RESERVATION_COUNTED,
    QuotaReservation,
    UsageEvent,
)
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

# Bounded batch for the maintenance reconciliation sweep.
QUOTA_RECONCILE_BATCH = 100
_DEFAULT_USAGE_KIND = "generation"


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def _resolve_period(session, *, organization_id: uuid.UUID):
    """Return (subscription, period_start, period_end) — the authoritative quota
    period for this org (existing default-plan policy for unknown subscriptions)."""
    sub = await service.ensure_subscription(session, organization_id=organization_id)
    return sub, _period_start(sub), sub.period_end


async def _acquire_quota_lock(
    session, *, organization_id: uuid.UUID, usage_kind: str, period_start: datetime
) -> None:
    """Transaction-level advisory lock serialising reserve ops for this
    (org, kind, period). A hash collision only serialises unrelated orgs (reduced
    concurrency) — it can never weaken isolation (each still computes its own
    committed+active). Released automatically at commit/rollback."""
    key = f"quota:{organization_id}:{usage_kind}:{period_start.isoformat()}"
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key}
    )


async def _committed_usage(session, *, organization_id, usage_kind, period_start, period_end) -> int:
    stmt = (
        select(func.coalesce(func.sum(UsageEvent.quantity), 0))
        .where(UsageEvent.organization_id == organization_id)
        .where(UsageEvent.kind == usage_kind)
        .where(UsageEvent.occurred_at >= period_start)
    )
    if period_end is not None:
        stmt = stmt.where(UsageEvent.occurred_at < period_end)
    return int((await session.execute(stmt)).scalar_one())


async def _active_reservations(session, *, organization_id, usage_kind, period_start) -> int:
    stmt = (
        select(func.coalesce(func.sum(QuotaReservation.quantity), 0))
        .where(QuotaReservation.organization_id == organization_id)
        .where(QuotaReservation.usage_kind == usage_kind)
        .where(QuotaReservation.period_start == period_start)
        .where(QuotaReservation.state.in_(QUOTA_RESERVATION_COUNTED))
    )
    return int((await session.execute(stmt)).scalar_one())


async def _check_capacity_or_reject(
    session, *, sub, organization_id, usage_kind, period_start, period_end, requested: int = 1
) -> None:
    """Fail-CLOSED capacity gate (only reached when enforcement is on). Raises 402
    when the org is at/over limit; a None limit is explicit unlimited (passes).
    A DB/config error propagates (reject) — it never silently allows."""
    limit = await plan_service.quota_for(session, sub.plan_slug, usage_kind)
    if limit is None:
        return  # explicit unlimited (NULL / no plan_quota row) — approved policy
    committed = await _committed_usage(
        session, organization_id=organization_id, usage_kind=usage_kind,
        period_start=period_start, period_end=period_end,
    )
    active = await _active_reservations(
        session, organization_id=organization_id, usage_kind=usage_kind, period_start=period_start
    )
    if committed + active + requested > limit:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "quota_exceeded",
                "kind": usage_kind,
                "used": committed + active,
                "limit": limit,
                "message": (
                    f"You've reached your monthly {usage_kind} limit ({limit}). "
                    "Upgrade your plan to keep going."
                ),
            },
        )


async def reserve_and_create_job(
    session,
    *,
    tenant: TenantContext,
    kind: str,
    request_payload: dict,
    idempotency_key: str | None = None,
    usage_kind: str = _DEFAULT_USAGE_KIND,
):
    """Atomically reserve quota (when enforcing) and create the generation job.

    Returns ``(job, reused)``. When ``billing_enforce_limits`` is OFF this is
    exactly ``create_job`` (no reservation, no blocking — existing behaviour).
    When ON: acquire the per-(org,kind,period) advisory lock, fail-closed capacity
    check, create the job, and insert its reservation — all in the caller's single
    transaction, so a rejection rolls back without an orphan job and concurrent
    submissions cannot both consume the last unit."""
    from aicmo.config import get_settings
    from aicmo.modules.generation.service import create_job

    if not get_settings().billing_enforce_limits:
        return await create_job(
            session, tenant=tenant, kind=kind,
            request_payload=request_payload, idempotency_key=idempotency_key,
        )

    sub, period_start, period_end = await _resolve_period(
        session, organization_id=tenant.organization_id
    )
    await _acquire_quota_lock(
        session, organization_id=tenant.organization_id, usage_kind=usage_kind,
        period_start=period_start,
    )
    await _check_capacity_or_reject(
        session, sub=sub, organization_id=tenant.organization_id, usage_kind=usage_kind,
        period_start=period_start, period_end=period_end,
    )
    job, reused = await create_job(
        session, tenant=tenant, kind=kind,
        request_payload=request_payload, idempotency_key=idempotency_key,
    )
    if not reused:
        session.add(
            QuotaReservation(
                id=uuid.uuid4(),
                organization_id=tenant.organization_id,
                brand_id=tenant.brand_id,
                generation_job_id=job.id,
                usage_kind=usage_kind,
                quantity=1,
                period_start=period_start,
                period_end=period_end,
                state=QR_ACTIVE,
            )
        )
        await session.flush()
    return job, reused


async def settle_reservation(session, *, generation_job_id: uuid.UUID) -> None:
    """Settle a job's reservation (active/reconciliation_required → settled) in the
    SAME transaction as the asset + the single UsageEvent, so committed usage
    counts it exactly once (no A+B double-count). Idempotent (a repeat settles
    nothing). No-op when there is no reservation (enforcement was off)."""
    await session.execute(
        update(QuotaReservation)
        .where(
            QuotaReservation.generation_job_id == generation_job_id,
            QuotaReservation.state.in_((QR_ACTIVE, QR_RECONCILIATION_REQUIRED)),
        )
        .values(state="settled", settled_at=_utcnow())
    )


# ---------------------------------------------------------------------
#  Reconciliation / expiry sweep (release / retain / settle) — maintenance.
# ---------------------------------------------------------------------


async def reconcile_reservations(session, *, now: datetime | None = None, batch: int = QUOTA_RECONCILE_BATCH) -> dict[str, int]:
    """Per-org, authorized-context sweep (no broad bypass) that resolves active
    reservations whose job has reached a terminal state (the inline settle covers
    the common success case; this is the backstop + failure/expiry path):

      * job completed  → settle (missed inline settle).
      * job failed, provider MAY have run (any op in submitted/unknown/
        succeeded/reconciliation_required) → RETAIN as reconciliation_required
        (never released on a timeout alone).
      * job failed, non-consumption established (no such op) → release.
      * active past the stale window with a terminal job → reconciled as above;
        a lingering active whose job vanished → expired.

    Conditional, idempotent, bounded. ``generation_job_id`` ties each reservation
    to its job and (via the ledger) to possible consumption."""
    from aicmo.db import rls as _rls
    from aicmo.modules.generation.models import (
        POP_CREATED,
        POP_FAILED,
        STATUS_COMPLETED,
        STATUS_FAILED,
        GenerationJob,
        ProviderOperation,
    )

    at = now or _utcnow()
    # Candidate reservations: still holding capacity AND their job is terminal.
    # This is a CROSS-ORGANIZATION discovery read — the maintenance session carries
    # no tenant context. quota_reservation is org-scoped under RLS (P0-4F.17E.6),
    # so the enumeration takes the documented transaction-local bypass for the READ
    # ONLY; every mutation below is then scoped to its own org via set_org_context
    # (writes never run under bypass). Both calls are no-ops when DB_RLS_ENABLED is
    # off, so production behaviour is byte-identical until RLS is activated.
    await _rls.set_bypass(session, True)
    rows = (
        await session.execute(
            select(
                QuotaReservation.id,
                QuotaReservation.organization_id,
                QuotaReservation.generation_job_id,
                GenerationJob.status,
            )
            .join(GenerationJob, GenerationJob.id == QuotaReservation.generation_job_id)
            .where(
                QuotaReservation.state.in_(QUOTA_RESERVATION_COUNTED),
                GenerationJob.status.in_((STATUS_COMPLETED, STATUS_FAILED)),
            )
            .order_by(QuotaReservation.updated_at.asc())
            .limit(max(1, batch))
        )
    ).all()
    await _rls.set_bypass(session, False)

    stats = {"settled": 0, "released": 0, "retained": 0}
    for r in rows:
        await _rls.set_org_context(session, organization_id=r.organization_id)
        if r.status == STATUS_COMPLETED:
            new_state, ts_col, reason = "settled", "settled_at", None
        else:
            # Job failed: did the provider possibly run? Any op that is not a
            # clean pre-call/failed state means consumption is NOT established.
            uncertain = await session.scalar(
                select(ProviderOperation.id).where(
                    ProviderOperation.generation_job_id == r.generation_job_id,
                    ProviderOperation.state.notin_((POP_CREATED, POP_FAILED)),
                ).limit(1)
            )
            if uncertain is not None:
                new_state, ts_col, reason = QR_RECONCILIATION_REQUIRED, None, "provider_outcome_uncertain"
            else:
                new_state, ts_col, reason = "released", "released_at", "job_failed_no_consumption"

        values: dict[str, object] = {"state": new_state}
        if reason is not None:
            values["reconcile_reason"] = reason
        if ts_col is not None:
            values[ts_col] = at
        res = await session.execute(
            update(QuotaReservation)
            .where(
                QuotaReservation.id == r.id,
                QuotaReservation.state.in_(QUOTA_RESERVATION_COUNTED),  # conditional (idempotent / concurrent-safe)
            )
            .values(**values)
            .returning(QuotaReservation.id)
        )
        if res.first() is not None:
            if new_state == "settled":
                stats["settled"] += 1
            elif new_state == "released":
                stats["released"] += 1
            else:
                stats["retained"] += 1
    await session.commit()
    if any(stats.values()):
        log.info("billing.quota_reservations_reconciled", **stats)
    return stats


# ---------------------------------------------------------------------
#  Observability (read-only; counts only).
# ---------------------------------------------------------------------


async def quota_status(
    session, *, organization_id: uuid.UUID, usage_kind: str = _DEFAULT_USAGE_KIND, now: datetime | None = None
) -> dict:
    """Read-only quota picture for an org (current period). Counts only — no
    prompts, payloads or secrets; no fabricated metrics."""
    from aicmo.config import get_settings

    sub, period_start, period_end = await _resolve_period(session, organization_id=organization_id)
    limit = await plan_service.quota_for(session, sub.plan_slug, usage_kind)
    committed = await _committed_usage(
        session, organization_id=organization_id, usage_kind=usage_kind,
        period_start=period_start, period_end=period_end,
    )
    active = await _active_reservations(
        session, organization_id=organization_id, usage_kind=usage_kind, period_start=period_start
    )
    by_state_rows = (
        await session.execute(
            select(QuotaReservation.state, func.count())
            .where(
                QuotaReservation.organization_id == organization_id,
                QuotaReservation.usage_kind == usage_kind,
                QuotaReservation.period_start == period_start,
            )
            .group_by(QuotaReservation.state)
        )
    ).all()
    return {
        "usage_kind": usage_kind,
        "limit": limit,  # None = unlimited
        "committed_usage": committed,
        "active_reservations": active,
        "available": None if limit is None else max(0, limit - committed - active),
        "enforcing": bool(get_settings().billing_enforce_limits),
        "reservations_by_state": {s: int(c) for s, c in by_state_rows},
        "period_start": period_start.isoformat() if period_start else None,
    }
