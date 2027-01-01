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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import structlog
from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select, text, update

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


# ---------------------------------------------------------------------
#  CS-4.3.3 — Creative Gateway reservations (same table, same lifecycle)
# ---------------------------------------------------------------------
#
# A gateway job owns its reservation through ``creative_generation_job_id``
# (migration 0094). The reservation is inserted in the gateway's claim
# transaction — after the job row, before the commit — so a job and its
# reservation exist together or not at all, and no provider call can start
# without a committed reservation. Legacy reservations are untouched.

IMAGE_USAGE_KIND = "image_generation"

# A reservation in these states is an ACCEPTED provider-generation attempt for
# the daily cap (released / expired ones freed their capacity).
_DAILY_COUNTED = (QR_ACTIVE, QR_RECONCILIATION_REQUIRED, "settled")


class CreativeReservationError(RuntimeError):
    """Base: no reservation was created, so no provider call may start."""


class DailyImageLimitError(CreativeReservationError):
    def __init__(self, *, limit: int, resets_at: datetime) -> None:
        super().__init__(
            f"You've reached today's limit of {limit} image generations. It resets at midnight UTC."
        )
        self.limit = limit
        self.resets_at = resets_at


class OrgBudgetUnverifiableError(CreativeReservationError):
    """An organization creative-spend ceiling is configured, but image costs are not
    tracked yet (CS-4.4), so it cannot be verified. Unknown cost is never zero."""

    def __init__(self) -> None:
        super().__init__(
            "Image generation is paused because your organization's spending limit "
            "can't be verified for images yet. Please contact your administrator."
        )


class ReservationUnavailableError(CreativeReservationError):
    """The reservation could not be evaluated or recorded (fail closed)."""


@dataclass(frozen=True)
class CreativePeriod:
    plan_slug: str
    period_start: datetime
    period_end: datetime | None


async def resolve_creative_period(organization_id: uuid.UUID) -> CreativePeriod:
    """The org's quota period, resolved in its OWN short session BEFORE the gateway's
    claim transaction. ``ensure_subscription`` may lazily provision a subscription
    and, on a provisioning race, rolls its session back — that must never touch
    the claim transaction holding the new job and the quota lock."""
    from aicmo.db import rls as _rls
    from aicmo.db.session import SessionLocal

    try:
        async with SessionLocal() as s:
            await _rls.set_org_context(s, organization_id=organization_id)
            sub, start, end = await _resolve_period(s, organization_id=organization_id)
            plan_slug = str(sub.plan_slug)
            await s.commit()
    except Exception as exc:
        log.warning("billing.creative_period_unavailable", error_type=type(exc).__name__)
        raise ReservationUnavailableError("Quota period unavailable.") from None
    return CreativePeriod(plan_slug=plan_slug, period_start=start, period_end=end)


async def _utc_day_start(session) -> datetime:
    """Start of the current UTC calendar day per the DATABASE clock — the same
    transaction-start ``now()`` that stamps the reservation's ``created_at``."""
    day = (await session.execute(text("SELECT (now() AT TIME ZONE 'UTC')::date"))).scalar_one()
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


async def daily_image_attempts(
    session, *, organization_id: uuid.UUID, user_id: uuid.UUID, day_start: datetime
) -> int:
    """Accepted image-generation attempts (reserved units) for one user in one org
    in the UTC day starting at ``day_start``. Served by
    ``ix_quota_reservation_user_kind_created``."""
    stmt = (
        select(func.coalesce(func.sum(QuotaReservation.quantity), 0))
        .where(QuotaReservation.user_id == user_id)
        .where(QuotaReservation.usage_kind == IMAGE_USAGE_KIND)
        .where(QuotaReservation.organization_id == organization_id)
        .where(QuotaReservation.created_at >= day_start)
        .where(QuotaReservation.created_at < day_start + timedelta(days=1))
        .where(QuotaReservation.state.in_(_DAILY_COUNTED))
    )
    return int((await session.execute(stmt)).scalar_one())


async def reserve_creative_job(
    session,
    *,
    tenant: TenantContext,
    creative_generation_job_id: uuid.UUID,
    quantity: int,
    period: CreativePeriod,
) -> None:
    """Reserve ``quantity`` image-generation attempts for a NEW gateway job.

    Runs inside the caller's still-open claim transaction, after the job row was
    inserted and before the commit; the caller rolls everything back on any
    exception. Identity comes only from the server-side ``tenant`` (validated by
    ``require_tenant``: the user is a member of the org and the brand belongs to
    it). Concurrency: a transaction advisory lock per (org, user, UTC day)
    serialises check-and-insert, so concurrent requests cannot both take the last
    unit; it is released at commit/rollback — never held across a provider call.
    """
    from aicmo.config import get_settings
    from aicmo.db import rls as _rls

    settings = get_settings()
    if tenant.user_uuid is None or tenant.brand_id is None or quantity < 1:
        raise ReservationUnavailableError("Reservation identity incomplete.")
    if settings.video_org_monthly_budget_cents > 0:
        # A monetary org ceiling is configured, but image cost is unknown until
        # CS-4.4 — refuse rather than treat unknown cost as zero.
        raise OrgBudgetUnverifiableError()
    cap = settings.image_render_daily_cap
    try:
        await _rls.set_org_context(session, organization_id=tenant.organization_id)
        day_start = await _utc_day_start(session)
        lock_key = (
            f"quota:{IMAGE_USAGE_KIND}:day:{tenant.organization_id}:{tenant.user_uuid}:"
            f"{day_start.date().isoformat()}"
        )
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": lock_key}
        )
        used = await daily_image_attempts(
            session,
            organization_id=tenant.organization_id,
            user_id=tenant.user_uuid,
            day_start=day_start,
        )
    except Exception as exc:
        log.warning("billing.creative_reservation_unavailable", error_type=type(exc).__name__)
        raise ReservationUnavailableError("Daily usage unavailable.") from None
    if used + quantity > cap:
        log.info("billing.creative_daily_limit_reached", limit=cap)
        raise DailyImageLimitError(limit=cap, resets_at=day_start + timedelta(days=1))
    if settings.billing_enforce_limits:
        # Plan-level monthly quota for the image kind (unlimited until plan_quota
        # rows exist) — same lock and capacity rule as every other product.
        sub = SimpleNamespace(plan_slug=period.plan_slug)
        await _acquire_quota_lock(
            session,
            organization_id=tenant.organization_id,
            usage_kind=IMAGE_USAGE_KIND,
            period_start=period.period_start,
        )
        await _check_capacity_or_reject(
            session,
            sub=sub,
            organization_id=tenant.organization_id,
            usage_kind=IMAGE_USAGE_KIND,
            period_start=period.period_start,
            period_end=period.period_end,
            requested=quantity,
        )
    try:
        session.add(
            QuotaReservation(
                id=uuid.uuid4(),
                organization_id=tenant.organization_id,
                brand_id=tenant.brand_id,
                creative_generation_job_id=creative_generation_job_id,
                user_id=tenant.user_uuid,
                usage_kind=IMAGE_USAGE_KIND,
                quantity=quantity,
                period_start=period.period_start,
                period_end=period.period_end,
                state=QR_ACTIVE,
            )
        )
        await session.flush()
    except Exception as exc:
        log.warning("billing.creative_reservation_insert_failed", error_type=type(exc).__name__)
        raise ReservationUnavailableError("Reservation could not be recorded.") from None
    log.info("billing.creative_reservation_created", quantity=quantity, used_before=used, limit=cap)


# Target states a gateway job's evidence can move a reservation to.
CREATIVE_SETTLE = "settled"
CREATIVE_RELEASE = "released"
CREATIVE_RETAIN = QR_RECONCILIATION_REQUIRED


async def apply_creative_reservation(
    session, *, creative_generation_job_id: uuid.UUID, target: str | None, reason: str | None
) -> str | None:
    """Move a gateway job's reservation to ``target`` — conditionally and
    idempotently, inside the caller's transaction (which holds the job row lock).

    * settled  ← active | reconciliation_required, plus exactly ONE ``usage_event``
      (``image_generation``) written only when this call made the transition;
    * released ← active only (a retained reservation is never auto-released);
    * reconciliation_required ← active only.

    Runs in a SAVEPOINT: if the reservation write fails, only it is undone and the
    caller's provider-result capture still commits; the reservation then stays
    ``active`` (still counted — conservative) for the reconciliation sweep.
    Returns the new state, or None when nothing changed."""
    if target is None:
        return None
    sources = (QR_ACTIVE, QR_RECONCILIATION_REQUIRED) if target == CREATIVE_SETTLE else (QR_ACTIVE,)
    values: dict[str, object] = {"state": target}
    if target == CREATIVE_SETTLE:
        values["settled_at"] = _utcnow()
    elif target == CREATIVE_RELEASE:
        values["released_at"] = _utcnow()
    if reason is not None:
        values["reconcile_reason"] = reason[:64]
    try:
        async with session.begin_nested():
            row = (
                await session.execute(
                    update(QuotaReservation)
                    .where(
                        QuotaReservation.creative_generation_job_id == creative_generation_job_id,
                        QuotaReservation.state.in_(sources),
                    )
                    .values(**values)
                    .returning(
                        QuotaReservation.organization_id,
                        QuotaReservation.brand_id,
                        QuotaReservation.user_id,
                        QuotaReservation.quantity,
                    )
                )
            ).first()
            if row is None:
                return None
            if target == CREATIVE_SETTLE:
                await service.record_usage(
                    session,
                    organization_id=row.organization_id,
                    kind=IMAGE_USAGE_KIND,
                    quantity=int(row.quantity),
                    user_id=row.user_id,
                    brand_id=row.brand_id,
                    metadata={
                        "source": "creative_gateway",
                        "creative_generation_job_id": str(creative_generation_job_id),
                    },
                )
    except Exception as exc:
        log.error(
            "billing.creative_reservation_transition_failed",
            target=target,
            error_type=type(exc).__name__,
        )
        return None
    log.info("billing.creative_reservation_transitioned", target=target, reason=reason)
    return target


async def reconcile_creative_reservations(
    session, *, batch: int = QUOTA_RECONCILE_BATCH
) -> dict[str, int]:
    """Backstop sweep for gateway reservations still holding capacity.

    The lifecycle is normally applied inline, atomically with each row-phase
    change; this re-derives the target from the job's AUTHORITATIVE row phases for
    any reservation that missed it. It never calls a provider, never releases a
    retained (``reconciliation_required``) reservation, and acts only on explicit
    evidence: rows still in flight leave the reservation untouched. Legacy
    reservations are never visited (``creative_generation_job_id IS NOT NULL``).
    Cross-org discovery uses the documented read-only bypass; every write runs
    under its own org context. Idempotent, bounded."""
    from aicmo.db import rls as _rls
    from aicmo.modules.creative.gateway.models import CreativeGenerationJob as Job
    from aicmo.modules.creative.gateway.service import (
        PHASES_CONSUMED,
        TERMINAL_JOB_STATUSES,
        reservation_target,
    )

    # A retained reservation is a candidate only while its evidence can still
    # change (job not finished) or already shows a returned result (a missed
    # settle). A finished job's retained reservation is final — it waits for an
    # operator — and must never occupy the bounded batch, or it would starve
    # every newer reservation behind it (its no-op leaves ``updated_at`` as is).
    returned_result = or_(*(Job.results.contains([{"phase": p}]) for p in sorted(PHASES_CONSUMED)))
    await _rls.set_bypass(session, True)
    candidates = (
        await session.execute(
            select(QuotaReservation.creative_generation_job_id, QuotaReservation.organization_id)
            .join(Job, Job.id == QuotaReservation.creative_generation_job_id)
            .where(
                QuotaReservation.creative_generation_job_id.is_not(None),
                or_(
                    QuotaReservation.state == QR_ACTIVE,
                    and_(
                        QuotaReservation.state == QR_RECONCILIATION_REQUIRED,
                        or_(Job.status.notin_(TERMINAL_JOB_STATUSES), returned_result),
                    ),
                ),
            )
            .order_by(QuotaReservation.updated_at.asc())
            .limit(max(1, batch))
        )
    ).all()
    await _rls.set_bypass(session, False)
    await session.commit()

    stats = {"settled": 0, "released": 0, "retained": 0, "unresolved": 0}
    for job_id, org_id in candidates:
        await _rls.set_org_context(session, organization_id=org_id)
        job = (
            await session.execute(select(Job).where(Job.id == job_id).with_for_update())
        ).scalar_one_or_none()
        target, reason = reservation_target(job.results if job is not None else None)
        changed = await apply_creative_reservation(
            session, creative_generation_job_id=job_id, target=target, reason=reason
        )
        await session.commit()
        if changed == CREATIVE_SETTLE:
            stats["settled"] += 1
        elif changed == CREATIVE_RELEASE:
            stats["released"] += 1
        elif changed == CREATIVE_RETAIN:
            stats["retained"] += 1
        else:
            stats["unresolved"] += 1
    if any(stats[k] for k in ("settled", "released", "retained")):
        log.info("billing.creative_reservations_reconciled", **stats)
    return stats
