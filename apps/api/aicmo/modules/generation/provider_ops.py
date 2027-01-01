"""Durable provider-operation ledger service (P0-4F.17C; hardened in P0-4F.17D).

One small, shared service that records the lifecycle of every external provider
operation made inside a generation job, so recovery never silently re-invokes a
paid provider and operators can reconcile attempts against assets/charges.

Integrated at exactly two provider-agnostic choke points (NOT in the five
executors): the LLM router (``operation="llm"``) and the image render boundary
(``operation="image[:slide]"``). Outside a generation scope every function is a
no-op, so non-generation LLM/image calls are unaffected.

State machine (models.py constants):
    created → submitted → succeeded | failed | unknown
    unknown → reconciliation_required
    (plus a provably-not-executed failure resets submitted → created for a
     bounded retry — see ``classify_failure`` / ``_reset_for_retry``.)

Cost-safety (OpenAI's idempotency contract is UNCONFIRMED — see 17B):
  * ``submitted`` is committed BEFORE the provider call. A crash before → no row
    → clean fresh retry; after → ``submitted`` (ambiguous, never recalled).
  * On a retry, an op in a non-retriable state (submitted/succeeded/unknown/…)
    is escalated and a terminal ``ProviderOperationReconciliationRequired`` is
    raised — the executor does NOT re-call the provider.
  * A timeout/connection error / 5xx-after-retries is classified ``unknown``
    (MAY have executed) — never ``failed`` and never auto-recalled.
  * Only a PROVABLY-not-executed failure (pre-submission error or a 429 rate
    limit — rejected before generation, no charge) is retry-eligible, and only
    via a BOUNDED ARQ retry (plus a ledger attempt cap). No exactly-once claim.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import IntegrityError

from aicmo.modules.generation.models import (
    POP_CREATED,
    POP_FAILED,
    POP_RECONCILIATION_REQUIRED,
    POP_SUBMITTED,
    POP_SUCCEEDED,
    POP_UNKNOWN,
    GenerationJob,
    ProviderOperation,
)
from aicmo.modules.generation.service import TerminalGenerationError

log = structlog.get_logger()

# A SUBMITTED op untouched for longer than this is treated as abandoned (its
# worker died mid-call) and swept to UNKNOWN (never recalled); a stale CREATED op
# never reached the provider and is swept to FAILED.
PROVIDER_OP_STALE_SECONDS = 900
# Ledger-level attempt cap (belt-and-suspenders with ARQ ``max_tries``): a logical
# operation re-submitted this many times is terminalized rather than looping.
LEDGER_MAX_ATTEMPTS = 3

_DETAIL_MAX = 200


class ProviderOperationReconciliationRequired(TerminalGenerationError):  # noqa: N818
    """A logical provider operation cannot be safely auto-retried — its prior
    attempt may already have reached (and been billed by) the provider. Terminal,
    so ARQ does NOT retry; the operation awaits an operator reconciliation
    decision."""


class ProviderPreSubmissionError(Exception):
    """Signals that the provider request was DEFINITELY never submitted (a local
    validation/serialization/config error). Classified retry-eligible: no
    external call occurred → no charge → a bounded retry is safe. Adapters/callers
    may raise this to opt a known pre-submission failure into bounded retry."""


@dataclass
class _OpHandle:
    """Yielded by :func:`record_provider_operation` so the caller can attach the
    provider's response id after a successful call (persisted as
    ``provider_reference``)."""

    provider_reference: str | None = None


def _utcnow() -> datetime:
    return datetime.now(UTC)


def classify_failure(exc: BaseException) -> tuple[str, str]:
    """Map a provider-call exception to ``(category, error_code)`` where category
    is ``"retry" | "unknown" | "failed"``. Timeouts, 4xx, 5xx are NOT treated
    identically; when it cannot be proven the request was never submitted, the
    outcome is ``unknown`` (ambiguous), never a definitive failure.

    * ``retry``   — provably NOT executed/charged: a ``ProviderPreSubmissionError``
                    or a 429 rate limit (rejected before generation).
    * ``unknown`` — ambiguous: timeout / connection reset / 408 / 409 / 5xx after
                    the SDK's own retries (the request MAY have executed).
    * ``failed``  — definitive provider rejection (other 4xx) or a confirmed-but-
                    unusable response (post-response validation).
    """
    code = type(exc).__name__[:64]
    if isinstance(exc, ProviderPreSubmissionError):
        return "retry", code
    name = type(exc).__name__.lower()
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "status", None)

    if "timeout" in name or "connection" in name or "connect" in name:
        return "unknown", code
    if isinstance(status, int):
        if status == 429:
            return "retry", code
        if status in (408, 409):
            return "unknown", code
        if 500 <= status <= 599:
            return "unknown", code
        if 400 <= status <= 499:
            return "failed", code
    if "ratelimit" in name:
        return "retry", code
    return "failed", code


@contextlib.asynccontextmanager
async def _isolated_session(ctx) -> AsyncIterator:
    """A dedicated session for a ledger write under the job's AUTHORIZED org RLS
    context (not a broad bypass). ``set_org_context`` is a no-op when
    DB_RLS_ENABLED is off, and uses SET LOCAL — so each call does exactly ONE
    transaction (one commit)."""
    from aicmo.db import rls as _rls
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        if ctx.organization_id:
            await _rls.set_org_context(s, organization_id=uuid.UUID(ctx.organization_id))
        yield s


async def _get(s, job_id: uuid.UUID, operation: str) -> ProviderOperation | None:
    return await s.scalar(
        select(ProviderOperation).where(
            ProviderOperation.generation_job_id == job_id,
            ProviderOperation.operation == operation,
        )
    )


async def _begin(ctx, operation: str, provider: str, model: str, key: str) -> None:
    """Create-or-claim the logical operation and commit ``submitted`` BEFORE the
    provider call. Raises ProviderOperationReconciliationRequired if a prior
    attempt already left the op in a non-retriable state (no recall), or if the
    ledger attempt cap is exhausted."""
    job_id = uuid.UUID(ctx.job_id)
    async with _isolated_session(ctx) as s:
        row = await _get(s, job_id, operation)
        if row is None:
            row = ProviderOperation(
                id=uuid.uuid4(),
                organization_id=uuid.UUID(ctx.organization_id),
                brand_id=uuid.UUID(ctx.brand_id),
                generation_job_id=job_id,
                operation=operation,
                provider=provider,
                model=model,
                idempotency_key=key,
                state=POP_CREATED,
                attempt_count=0,
            )
            try:
                async with s.begin_nested():
                    s.add(row)
                    await s.flush()
            except IntegrityError:
                row = await _get(s, job_id, operation)

        if row is None:  # pragma: no cover - defensive
            raise ProviderOperationReconciliationRequired("ledger row vanished")

        if row.state == POP_CREATED:
            if (row.attempt_count or 0) >= LEDGER_MAX_ATTEMPTS:
                row.state = POP_FAILED
                row.last_error_code = "max_attempts_exhausted"
                row.completed_at = _utcnow()
                await s.commit()
                raise ProviderOperationReconciliationRequired(
                    "Provider operation exceeded the attempt cap."
                )
            row.state = POP_SUBMITTED
            row.provider = provider
            row.model = model
            row.idempotency_key = key
            row.attempt_count = (row.attempt_count or 0) + 1
            row.last_error_code = None
            row.completed_at = None
            await s.commit()
            return

        if row.state == POP_SUBMITTED:
            row.state = POP_UNKNOWN
            row.last_error_code = "interrupted_in_flight"
            await s.commit()
            raise ProviderOperationReconciliationRequired(
                "A prior attempt was in-flight to the provider; outcome unknown."
            )
        if row.state == POP_SUCCEEDED:
            row.state = POP_RECONCILIATION_REQUIRED
            row.last_error_code = "succeeded_result_unrecoverable"
            await s.commit()
            raise ProviderOperationReconciliationRequired(
                "Provider operation already succeeded but its result is not "
                "recoverable; operator reconciliation required."
            )
        raise ProviderOperationReconciliationRequired(
            f"Provider operation is in non-retriable state {row.state!r}."
        )


async def _finish(
    ctx, operation: str, *, state: str, error_code: str | None, provider_reference: str | None = None
) -> None:
    """Record the observed outcome. Never clobbers an already-succeeded row, and
    never erases a known provider reference with an empty value."""
    job_id = uuid.UUID(ctx.job_id)
    async with _isolated_session(ctx) as s:
        row = await _get(s, job_id, operation)
        if row is None or row.state == POP_SUCCEEDED:
            return
        row.state = state
        row.last_error_code = error_code
        if provider_reference:  # no-clobber: only set a non-empty reference
            row.provider_reference = provider_reference
        if state in (POP_SUCCEEDED, POP_FAILED):
            row.completed_at = _utcnow()
        await s.commit()


async def _reset_for_retry(ctx, operation: str, error_code: str) -> None:
    """A provably-not-executed failure (pre-submission / 429): reset the op to
    CREATED so the BOUNDED ARQ retry re-submits it. Never recalls the provider
    here; the attempt cap in ``_begin`` bounds the loop."""
    job_id = uuid.UUID(ctx.job_id)
    async with _isolated_session(ctx) as s:
        row = await _get(s, job_id, operation)
        if row is None or row.state == POP_SUCCEEDED:
            return
        row.state = POP_CREATED
        row.last_error_code = error_code
        await s.commit()


@contextlib.asynccontextmanager
async def record_provider_operation(
    operation: str, *, provider: str, model: str
) -> AsyncIterator[_OpHandle | None]:
    """Wrap one external provider call with the durable ledger lifecycle.

    No-op outside a generation scope. Within a scope: commits ``submitted``
    before the call, then ``succeeded`` (persisting the handle's
    ``provider_reference``) on success, or classifies the failure
    (retry/unknown/failed) on exception. Raises terminal
    ProviderOperationReconciliationRequired if the operation cannot be safely
    re-invoked.
    """
    from aicmo.llm.idempotency import (
        current_generation_context,
        provider_idempotency_key,
    )

    ctx = current_generation_context()
    if ctx is None or not ctx.organization_id or not ctx.brand_id:
        yield None
        return

    if operation in ctx.used_operations:
        raise RuntimeError(
            f"provider operation {operation!r} used twice in one generation job; "
            "give the second call a distinct operation label"
        )
    ctx.used_operations.add(operation)

    key = provider_idempotency_key(operation) or ""
    await _begin(ctx, operation, provider, model, key)  # may raise (no recall)
    handle = _OpHandle()
    try:
        yield handle
    except Exception as exc:
        category, code = classify_failure(exc)
        if category == "retry":
            await _reset_for_retry(ctx, operation, code)
        elif category == "unknown":
            await _finish(ctx, operation, state=POP_UNKNOWN, error_code=code)
        else:
            await _finish(ctx, operation, state=POP_FAILED, error_code=code)
        raise
    else:
        await _finish(
            ctx,
            operation,
            state=POP_SUCCEEDED,
            error_code=None,
            provider_reference=handle.provider_reference,
        )


# ---------------------------------------------------------------------
#  Recovery sweep (worker-death backstop) — status-only, never recalls.
# ---------------------------------------------------------------------


async def sweep_stale_provider_operations(session, *, now: datetime | None = None) -> int:
    """Per-organization, AUTHORIZED-context sweep (no broad bypass): stale
    SUBMITTED → UNKNOWN (may have executed; never recalled), stale CREATED →
    FAILED (never submitted → no external effect). Returns the number swept.

    ``provider_operations`` is an operational table NOT in the RLS policy set, so
    enumerating orgs with stale ops needs no bypass; the per-org context is set
    for forward-compatibility + consistency with the request path.
    """
    from aicmo.db import rls as _rls

    at = now or _utcnow()
    cutoff = at - timedelta(seconds=PROVIDER_OP_STALE_SECONDS)
    org_ids = (
        await session.execute(
            select(ProviderOperation.organization_id)
            .where(
                ProviderOperation.state.in_((POP_SUBMITTED, POP_CREATED)),
                ProviderOperation.updated_at <= cutoff,
            )
            .distinct()
        )
    ).scalars().all()

    swept = 0
    for org_id in org_ids:
        await _rls.set_org_context(session, organization_id=org_id)
        r1 = await session.execute(
            update(ProviderOperation)
            .where(
                ProviderOperation.organization_id == org_id,
                ProviderOperation.state == POP_SUBMITTED,
                ProviderOperation.updated_at <= cutoff,
            )
            .values(state=POP_UNKNOWN, last_error_code="stale_submitted_swept")
            .returning(ProviderOperation.id)
        )
        r2 = await session.execute(
            update(ProviderOperation)
            .where(
                ProviderOperation.organization_id == org_id,
                ProviderOperation.state == POP_CREATED,
                ProviderOperation.updated_at <= cutoff,
            )
            .values(state=POP_FAILED, last_error_code="stale_created_swept", completed_at=at)
            .returning(ProviderOperation.id)
        )
        swept += len(r1.fetchall()) + len(r2.fetchall())
    await session.commit()
    if swept:
        log.warning("provider_ops.swept_stale", count=swept)
    return swept


# ---------------------------------------------------------------------
#  Operator reconciliation (read-only; redacts everything sensitive).
# ---------------------------------------------------------------------


async def reconciliation_summary(session) -> dict[str, int]:
    """System-wide (cross-tenant) state counts — for a trusted operator running
    this service directly (no API surface; see 17D report on the missing global
    operator role). Exposes only states + totals, never customer data."""
    rows = (
        await session.execute(
            select(ProviderOperation.state, func.count()).group_by(ProviderOperation.state)
        )
    ).all()
    summary = {f"state_{s}": int(c) for s, c in rows}
    summary["open_total"] = sum(
        summary.get(f"state_{s}", 0)
        for s in (POP_SUBMITTED, POP_UNKNOWN, POP_RECONCILIATION_REQUIRED)
    )
    return summary


async def reconciliation_report(
    session,
    *,
    organization_id: uuid.UUID,
    brand_id: uuid.UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """TENANT-SCOPED, read-only reconciliation. Returns state counts + the
    consistency gaps + a bounded, paginated list of open operations. Redacts all
    sensitive fields (the ledger stores none). Distinguishes internal usage
    charges from external provider cost — the latter is NOT computed here."""
    from aicmo.modules.billing.models import UsageEvent

    limit = max(1, min(int(limit), _DETAIL_MAX))
    offset = max(0, int(offset))
    scope = [ProviderOperation.organization_id == organization_id]
    if brand_id is not None:
        scope.append(ProviderOperation.brand_id == brand_id)

    rows = (
        await session.execute(
            select(ProviderOperation.state, func.count()).where(*scope).group_by(ProviderOperation.state)
        )
    ).all()
    counts = {s: int(c) for s, c in rows}
    by_state = {
        s: counts.get(s, 0)
        for s in (
            POP_CREATED,
            POP_SUBMITTED,
            POP_SUCCEEDED,
            POP_FAILED,
            POP_UNKNOWN,
            POP_RECONCILIATION_REQUIRED,
        )
    }

    stale_cutoff = _utcnow() - timedelta(seconds=PROVIDER_OP_STALE_SECONDS)
    stale_submitted = int(
        (
            await session.execute(
                select(func.count())
                .select_from(ProviderOperation)
                .where(*scope, ProviderOperation.state == POP_SUBMITTED, ProviderOperation.updated_at <= stale_cutoff)
            )
        ).scalar_one()
    )

    succeeded_without_asset = int(
        (
            await session.execute(
                select(func.count())
                .select_from(ProviderOperation)
                .join(GenerationJob, GenerationJob.id == ProviderOperation.generation_job_id)
                .where(*scope, ProviderOperation.state == POP_SUCCEEDED, GenerationJob.result_content_id.is_(None))
            )
        ).scalar_one()
    )

    charge_without_succeeded = int(
        (
            await session.execute(
                select(func.count())
                .select_from(UsageEvent)
                .where(
                    UsageEvent.organization_id == organization_id,
                    UsageEvent.generation_job_id.is_not(None),
                    ~exists().where(
                        ProviderOperation.generation_job_id == UsageEvent.generation_job_id,
                        ProviderOperation.state == POP_SUCCEEDED,
                    ),
                )
            )
        ).scalar_one()
    )

    # Completed metered jobs (strategist has no metering) with an asset but no charge.
    asset_without_charge = int(
        (
            await session.execute(
                select(func.count())
                .select_from(GenerationJob)
                .where(
                    GenerationJob.organization_id == organization_id,
                    GenerationJob.status == "completed",
                    GenerationJob.result_content_id.is_not(None),
                    GenerationJob.kind != "strategy",
                    ~exists().where(UsageEvent.generation_job_id == GenerationJob.id),
                )
            )
        ).scalar_one()
    )

    detail_rows = (
        await session.execute(
            select(ProviderOperation)
            .where(
                *scope,
                ProviderOperation.state.in_(
                    (POP_SUBMITTED, POP_UNKNOWN, POP_RECONCILIATION_REQUIRED)
                ),
            )
            .order_by(ProviderOperation.updated_at.asc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    open_operations = [
        {
            "id": str(r.id),
            "generation_job_id": str(r.generation_job_id),
            "operation": r.operation,
            "provider": r.provider,
            "model": r.model,
            "state": r.state,
            "provider_reference": r.provider_reference,
            "attempt_count": r.attempt_count,
            "last_error_code": r.last_error_code,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r in detail_rows
    ]

    return {
        "total": sum(by_state.values()),
        "by_state": by_state,
        "open_total": by_state[POP_SUBMITTED] + by_state[POP_UNKNOWN] + by_state[POP_RECONCILIATION_REQUIRED],
        "stale_submitted": stale_submitted,
        "succeeded_without_asset": succeeded_without_asset,
        "asset_without_internal_charge": asset_without_charge,
        "charge_without_succeeded_operation": charge_without_succeeded,
        "open_operations": open_operations,
        "pagination": {"limit": limit, "offset": offset, "returned": len(open_operations)},
        "cost_note": (
            "Counts are internal control-plane signals. Internal usage charges "
            "are distinct from EXTERNAL provider cost, which is not computed here."
        ),
    }
