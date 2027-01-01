"""CS-1 creative gateway — phased, recoverable image generation (CS-4.1a).

Every selected model is ONE logical provider operation, persisted as one row of
``creative_generation_job.results`` with an explicit ``phase``::

    prepared ──claim──▶ provider_started ──┬──▶ storage_pending ──┬──▶ stored
       │                                   ├──▶ provider_failed    └──▶ result_lost
       └──▶ provider_failed                ├──▶ provider_unknown
            (never sent)                   └──▶ result_unusable

plus an independent ``accounting`` state (``not_applicable | pending | recorded``).

Guarantees (no schema change — existing JSONB columns + status strings):

* Each phase change is its own SHORT transaction under a row lock
  (``SELECT … FOR UPDATE`` + compare-and-set on the phase). No transaction or
  lock is held while the provider call runs.
* ``prepared → provider_started`` is committed BEFORE the provider call, and only
  one caller can win that claim, so one logical operation is sent at most once by
  this system (the executor's bounded re-sends are limited to provably
  unprocessed requests and reuse the same idempotency key).
* A successful provider response is captured durably (usage + a bounded,
  transient base64 copy in ``params.capture``) in the SAME commit that records
  success, BEFORE storage or accounting run. Storage and accounting failures
  leave the row recoverable; recovery reuses the captured bytes and NEVER calls
  the provider.
* Ambiguous outcomes become ``provider_unknown`` and are never retried.
* Terminal jobs (``succeeded | partial | failed | outcome_unknown``) are never
  reopened. Delivery is at-least-once with de-duplication (deterministic storage
  key; accounting insert + state flip in one locked transaction) — not
  exactly-once.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from aicmo.db import rls as _rls
from aicmo.llm.idempotency import generation_idempotency_scope
from aicmo.modules.ai_audit.service import (
    ACTION_GENERATE_CREATIVE,
    STATUS_FAILED,
    STATUS_PARTIAL,
    STATUS_SUCCESS,
    record_ai_generation,
)
from aicmo.modules.billing import reservation as billing_reservation
from aicmo.modules.creative.cost import record_cost
from aicmo.modules.creative.gateway import idempotency as idem
from aicmo.modules.creative.gateway.executor import (
    OUTCOME_UNKNOWN,
    OUTCOME_UNUSABLE,
    GenerationError,
    GenerationOutcomeUnknownError,
    GenerationOutput,
    generate_image,
)
from aicmo.modules.creative.gateway.models import CreativeGenerationJob
from aicmo.modules.creative.gateway.registry import ModelCapability
from aicmo.modules.creative.gateway.selection import (
    SelectionError,
    SelectionPlan,
    plan_selection,
)
from aicmo.modules.creative.storage.base import StorageBackend, StorageRef
from aicmo.modules.creative.storage.registry import get_storage_backend
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

# CS-4.3.1 — an admission check for a NEWLY created job (e.g. the per-user rate
# limit). Called after the job row is inserted but BEFORE the T0 commit, so a
# rejection rolls the claim back: no job row, no provider call. Never called for
# replays, conflicts or same-key race losers.
Admission = Callable[[], Awaitable[None]]

# --- per-operation phases -------------------------------------------------
PHASE_PREPARED = "prepared"
PHASE_PROVIDER_STARTED = "provider_started"
PHASE_PROVIDER_FAILED = "provider_failed"
PHASE_PROVIDER_UNKNOWN = "provider_unknown"
PHASE_RESULT_UNUSABLE = "result_unusable"
PHASE_STORAGE_PENDING = "storage_pending"
PHASE_STORED = "stored"
PHASE_RESULT_LOST = "result_lost"

_TRANSITIONS: dict[str, frozenset[str]] = {
    PHASE_PREPARED: frozenset({PHASE_PROVIDER_STARTED, PHASE_PROVIDER_FAILED}),
    PHASE_PROVIDER_STARTED: frozenset(
        {
            PHASE_STORAGE_PENDING,
            PHASE_PROVIDER_FAILED,
            PHASE_PROVIDER_UNKNOWN,
            PHASE_RESULT_UNUSABLE,
        }
    ),
    PHASE_STORAGE_PENDING: frozenset({PHASE_STORED, PHASE_RESULT_LOST}),
}

# Public per-result status (the API / UI contract).
_PUBLIC_STATUS: dict[str, str] = {
    PHASE_PREPARED: "running",
    PHASE_PROVIDER_STARTED: "running",
    PHASE_STORAGE_PENDING: "pending",
    PHASE_STORED: "succeeded",
    PHASE_PROVIDER_FAILED: "failed",
    PHASE_RESULT_UNUSABLE: "failed",
    PHASE_RESULT_LOST: "failed",
    PHASE_PROVIDER_UNKNOWN: "unknown",
}

ACCT_NOT_APPLICABLE = "not_applicable"
ACCT_PENDING = "pending"
ACCT_RECORDED = "recorded"

# --- job statuses (String(16)) -------------------------------------------
JOB_RUNNING = "running"
JOB_RECOVERING = "recovering"
JOB_SUCCEEDED = "succeeded"
JOB_PARTIAL = "partial"
JOB_FAILED = "failed"
JOB_OUTCOME_UNKNOWN = "outcome_unknown"
TERMINAL_JOB_STATUSES = frozenset({JOB_SUCCEEDED, JOB_PARTIAL, JOB_FAILED, JOB_OUTCOME_UNKNOWN})

# --- bounds ---------------------------------------------------------------
_CAPTURE_KEY = "capture"
# Raw bytes captured durably in JSONB. GPT Image PNGs observed ≈0.8 MB; the cap
# keeps a pathological payload out of the row (it then has no durable copy and a
# storage failure becomes an explicit, logged `result_lost`).
_CAPTURE_MAX_BYTES = 12 * 1024 * 1024
_STORAGE_INLINE_ATTEMPTS = 2
_STORAGE_INLINE_BACKOFF_S = 0.25
# Per downstream step (storage / accounting), inline attempts included.
_RECOVERY_MAX_ATTEMPTS = 6
_RECOVERY_BACKOFF_BASE_S = 30
_RECOVERY_BACKOFF_CAP_S = 3600
# The automatic sweep leaves a fresh row to the request that owns it.
_RECOVERY_GRACE_S = 120
# Far above the executor's worst case (_MAX_ATTEMPTS x _TIMEOUT_S + backoff ≈ 150 s).
_PROVIDER_STALE_S = 900
_SWEEP_BATCH = 25

_MSG_STORAGE_PENDING = (
    "The image was generated but could not be saved yet. DM Tool will keep trying to "
    "save it — it will not be generated (or billed) again."
)
_MSG_RESULT_LOST = (
    "The image was generated but could not be saved, and no recoverable copy was kept. "
    "Usage was recorded."
)
_MSG_ABANDONED_IN_FLIGHT = (
    "The request to the image provider was interrupted before a result was recorded. "
    "It may have generated (and billed) an image, so DM Tool did not retry automatically."
)
_MSG_ABANDONED_BEFORE_CALL = (
    "Generation was interrupted before the image provider was called. Nothing was billed."
)
_MSG_EXECUTOR_CRASH = (
    "Generation failed unexpectedly while contacting the image provider. It may have "
    "generated (and billed) an image, so DM Tool did not retry automatically."
)
_MSG_NO_EXECUTOR = "This task has no verified executor in CS-1."


class InvalidTransitionError(RuntimeError):
    """A phase change the state machine does not allow (a bug or a lost race)."""


class GatewayPersistenceError(RuntimeError):
    """The provider returned a result, but it could not be recorded durably."""


@dataclass(frozen=True)
class _JobRef:
    """Plain identifiers, safe to read after a rollback expired the ORM object."""

    id: uuid.UUID
    organization_id: uuid.UUID
    brand_id: uuid.UUID


# --------------------------------------------------------------------------
#  Row + payload helpers (JSONB: always reassign a new object).
# --------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.isoformat()


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _operation_id(job_id: uuid.UUID, model_id: str) -> str:
    """Stable identity of one logical provider operation (job x model). Feeds the
    provider idempotency key, so it never changes across internal retries."""
    return str(uuid.uuid5(job_id, f"creative-gateway:{model_id}"))


def _storage_key(ref: _JobRef, model_id: str) -> str:
    return f"gateway/{ref.brand_id}/{ref.id}/{model_id}.png"


def phase_of(row: dict[str, Any]) -> str:
    phase = row.get("phase")
    if phase:
        return str(phase)
    # Rows written before CS-4.1a carry only a terminal public status.
    return PHASE_STORED if row.get("status") == "succeeded" else PHASE_PROVIDER_FAILED


def _new_row(job_id: uuid.UUID, model: ModelCapability) -> dict[str, Any]:
    return {
        "model_id": model.model_id,
        "provider": model.provider,
        "status": _PUBLIC_STATUS[PHASE_PREPARED],
        "phase": PHASE_PREPARED,
        "phase_at": _iso(_now()),
        "op_id": _operation_id(job_id, model.model_id),
        "error": None,
        "error_code": None,
        "duration_ms": None,
        "cost_cents": None,
        "cost_unit": model.cost_unit,
        "usage_tokens": None,
        "width": None,
        "height": None,
        "mime_type": None,
        "storage_backend": None,
        "storage_key": None,
        "provider_request_id": None,
        "provider_attempts": 0,
        "accounting": None,
        "result_captured": False,
        "storage_attempts": 0,
        "accounting_attempts": 0,
        "storage_exhausted": False,
        "accounting_exhausted": False,
    }


def _row(job: CreativeGenerationJob, model_id: str) -> dict[str, Any] | None:
    for row in job.results or []:
        if row.get("model_id") == model_id:
            return dict(row)
    return None


def _set_row(job: CreativeGenerationJob, model_id: str, **changes: Any) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    updated: dict[str, Any] | None = None
    for current in job.results or []:
        row = dict(current)
        if row.get("model_id") == model_id:
            if "phase" in changes:
                src, dst = phase_of(row), changes["phase"]
                if dst not in _TRANSITIONS.get(src, frozenset()):
                    raise InvalidTransitionError(f"{src} -> {dst}")
                changes.setdefault("status", _PUBLIC_STATUS[dst])
            row.update(changes)
            row["phase_at"] = _iso(_now())
            updated = row
        rows.append(row)
    if updated is None:
        raise InvalidTransitionError(f"unknown operation {model_id!r}")
    job.results = rows
    return updated


def _put_capture(
    job: CreativeGenerationJob, model_id: str, data: bytes, mime: str, digest: str
) -> None:
    params = dict(job.params or {})
    capture = dict(params.get(_CAPTURE_KEY) or {})
    capture[model_id] = {
        "b64": base64.b64encode(data).decode("ascii"),
        "sha256": digest,
        "mime": mime,
        "bytes": len(data),
    }
    params[_CAPTURE_KEY] = capture
    job.params = params


def _get_capture(job: CreativeGenerationJob, model_id: str) -> tuple[bytes, str] | None:
    entry = ((job.params or {}).get(_CAPTURE_KEY) or {}).get(model_id)
    if not entry:
        return None
    try:
        data = base64.b64decode(entry["b64"], validate=True)
    except (KeyError, binascii.Error, ValueError):
        return None
    if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
        return None
    return data, str(entry.get("mime") or "image/png")


def _drop_capture(job: CreativeGenerationJob, model_id: str) -> None:
    params = dict(job.params or {})
    capture = dict(params.get(_CAPTURE_KEY) or {})
    if model_id in capture:
        capture.pop(model_id)
        if capture:
            params[_CAPTURE_KEY] = capture
        else:
            params.pop(_CAPTURE_KEY, None)
        job.params = params


def _recovery_backoff(attempts: int) -> timedelta:
    seconds = min(_RECOVERY_BACKOFF_CAP_S, _RECOVERY_BACKOFF_BASE_S * (2 ** max(0, attempts - 1)))
    return timedelta(seconds=seconds)


def _due(row: dict[str, Any], field: str, now: datetime) -> bool:
    at = _parse(row.get(field))
    return at is None or at <= now


def derive_job_status(rows: list[dict[str, Any]]) -> str:
    phases = [phase_of(row) for row in rows]
    if not rows or any(p in (PHASE_PREPARED, PHASE_PROVIDER_STARTED) for p in phases):
        return JOB_RUNNING
    if PHASE_STORAGE_PENDING in phases or any(r.get("accounting") == ACCT_PENDING for r in rows):
        return JOB_RECOVERING
    stored = phases.count(PHASE_STORED)
    if stored == len(rows):
        return JOB_SUCCEEDED
    if stored:
        return JOB_PARTIAL
    if PHASE_PROVIDER_UNKNOWN in phases:
        return JOB_OUTCOME_UNKNOWN
    return JOB_FAILED


def _audit_status(status: str) -> tuple[str, str | None]:
    return {
        JOB_SUCCEEDED: (STATUS_SUCCESS, None),
        JOB_PARTIAL: (STATUS_PARTIAL, None),
        JOB_RECOVERING: (STATUS_PARTIAL, "recovery_pending"),
        JOB_OUTCOME_UNKNOWN: (STATUS_FAILED, "provider_outcome_unknown"),
    }.get(status, (STATUS_FAILED, None))


# --------------------------------------------------------------------------
#  Transactions.
# --------------------------------------------------------------------------
async def _lock(session: AsyncSession, ref: _JobRef, job: CreativeGenerationJob) -> None:
    """Begin a short transaction holding the job row lock, with fresh state.

    RLS GUCs are transaction-local, so every phase transaction re-applies the
    job's own (already authorized) organization context. No-op when RLS is off."""
    await _rls.set_org_context(session, organization_id=ref.organization_id)
    await session.refresh(job, with_for_update=True)


async def _safe_rollback(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except Exception:  # a dead connection must not mask the original failure
        log.warning("gateway.rollback_failed")


# CS-4.3.3 — what each row phase means for the job's financial reservation. The
# single source of truth for both the inline lifecycle and the reconciliation
# sweep. ``result_unusable`` counts as consumed: the provider processed the
# request (approved policy). ``provider_failed`` covers only outcomes where no
# generation happened (never sent, explicit refusal/rejection, no executor).
PHASES_CONSUMED = frozenset(
    {PHASE_STORAGE_PENDING, PHASE_STORED, PHASE_RESULT_LOST, PHASE_RESULT_UNUSABLE}
)


def reservation_target(results: list[Any] | None) -> tuple[str | None, str | None]:
    """``(target, reason)`` for the job's reservation given its row phases, or
    ``(None, None)`` while any operation is still in flight / evidence is missing."""
    rows = [r for r in (results or []) if isinstance(r, dict)]
    if not rows:
        return None, None
    phases = [phase_of(r) for r in rows]
    if any(p in PHASES_CONSUMED for p in phases):
        return billing_reservation.CREATIVE_SETTLE, "provider_returned_result"
    if any(p == PHASE_PROVIDER_UNKNOWN for p in phases):
        return billing_reservation.CREATIVE_RETAIN, "provider_outcome_uncertain"
    if all(p == PHASE_PROVIDER_FAILED for p in phases):
        codes = {str(r.get("error_code") or "provider_failed") for r in rows}
        return billing_reservation.CREATIVE_RELEASE, f"no_generation:{','.join(sorted(codes))}"
    return None, None


async def _sync_reservation(session: AsyncSession, job: CreativeGenerationJob) -> None:
    """Apply the reservation transition implied by ``job``'s rows, inside the
    caller's transaction (which holds the job row lock), so the reservation and
    the row phase commit together. A no-op for jobs without a reservation."""
    target, reason = reservation_target(job.results)
    await billing_reservation.apply_creative_reservation(
        session, creative_generation_job_id=job.id, target=target, reason=reason
    )


async def _reserve_or_rollback(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    job_id: uuid.UUID,
    quantity: int,
    period: billing_reservation.CreativePeriod,
) -> None:
    """Reserve for a NEW job inside its still-open claim transaction; on ANY
    failure roll the uncommitted job insert back and re-raise (no paid job without
    a reservation)."""
    try:
        await billing_reservation.reserve_creative_job(
            session,
            tenant=tenant,
            creative_generation_job_id=job_id,
            quantity=quantity,
            period=period,
        )
    except BaseException:
        await _safe_rollback(session)
        raise


async def _admit_or_rollback(session: AsyncSession, admission: Admission | None) -> None:
    """Run the admission check inside the still-open claim transaction; on ANY
    failure roll the uncommitted job insert back and re-raise (no partial job)."""
    if admission is None:
        return
    try:
        await admission()
    except BaseException:
        await _safe_rollback(session)
        raise


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _try_put(
    storage: StorageBackend, key: str, data: bytes, mime: str
) -> tuple[StorageRef | None, str | None]:
    try:
        return storage.put(key=key, data=data, content_type=mime), None
    except Exception as exc:  # class name only: messages can carry paths/credentials
        return None, type(exc).__name__


# --------------------------------------------------------------------------
#  Request path.
# --------------------------------------------------------------------------
async def run_generation(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    mode: str,
    task: str,
    prompt: str,
    model_ids: list[str] | None,
    aspect_ratio: str | None,
    resolution: str | None,
    admission: Admission | None = None,
) -> CreativeGenerationJob:
    brand_id = tenant.brand_id
    if brand_id is None:
        raise SelectionError("A brand is required for generation.")
    plan = plan_selection(
        mode=mode,
        task=task,
        model_ids=model_ids,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
    )
    # CS-4.3.3 — resolved in its own session, before the claim transaction.
    period = await billing_reservation.resolve_creative_period(tenant.organization_id)
    job_id = uuid.uuid4()
    job = CreativeGenerationJob(
        id=job_id,
        organization_id=tenant.organization_id,
        brand_id=brand_id,
        user_id=tenant.user_id,
        mode=mode,
        task=task,
        status=JOB_RUNNING,
        prompt=prompt,
        params=_job_params(plan, aspect_ratio=aspect_ratio, resolution=resolution),
        explanation=plan.explanation,
        results=[_new_row(job_id, model) for model in plan.models],
        attempt_count=0,
    )
    session.add(job)
    await session.flush()
    # CS-4.3.3 — the job and its reservation commit together, or not at all.
    await _reserve_or_rollback(
        session, tenant=tenant, job_id=job_id, quantity=len(plan.models), period=period
    )
    await _admit_or_rollback(session, admission)
    # T0 — every operation is durable as `prepared` before any provider call.
    await session.commit()
    ref = _JobRef(id=job_id, organization_id=tenant.organization_id, brand_id=brand_id)
    await _execute_job(
        session,
        ref,
        job,
        plan,
        tenant=tenant,
        task=task,
        prompt=prompt,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
    )
    return job


def _job_params(
    plan: SelectionPlan, *, aspect_ratio: str | None, resolution: str | None
) -> dict[str, Any]:
    return {
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
        "model_ids": [model.model_id for model in plan.models],
    }


async def _execute_job(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    plan: SelectionPlan,
    *,
    tenant: TenantContext,
    task: str,
    prompt: str,
    aspect_ratio: str | None,
    resolution: str | None,
) -> None:
    """Run every operation of a job whose T0 is already committed (CS-4.1a flow)."""
    log.info("gateway.job.prepared", job_id=str(ref.id), operations=len(plan.models))
    storage = get_storage_backend()
    for model in plan.models:
        await _run_operation(
            session,
            ref,
            job,
            model,
            storage,
            task=task,
            prompt=prompt,
            aspect_ratio=aspect_ratio or "1:1",
            resolution=resolution,
        )
    await _finalize(session, ref, job, tenant=tenant)
    await session.refresh(job)


# --------------------------------------------------------------------------
#  Request idempotency (CS-4.1b.2) — the unique index is the arbiter.
# --------------------------------------------------------------------------
# Bounded retries for the rare case where the row that won the conflict is gone
# again before it can be read (e.g. its brand was deleted in between).
_CLAIM_ATTEMPTS = 3
_CONFLICT_MESSAGE = (
    "This request key was already used for a different generation. Start a new generation instead."
)


class IdempotencyConflictError(RuntimeError):
    """The key is bound to a different request or to another user's submission.
    Deliberately carries no job details."""


@dataclass(frozen=True)
class GenerationSubmission:
    job: CreativeGenerationJob
    # True when an existing job was returned instead of creating one.
    replayed: bool


async def submit_generation(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    mode: str,
    task: str,
    prompt: str,
    model_ids: list[str] | None,
    aspect_ratio: str | None,
    resolution: str | None,
    idempotency_key: str | None,
    admission: Admission | None = None,
) -> GenerationSubmission:
    """Create-or-replay a generation for ``idempotency_key``.

    Without a key this is exactly ``run_generation``. With a key, at most one job ever
    exists per (organization, brand, key): the first request creates and runs it; every
    other request — retried, concurrent, or after completion — gets that job back
    without the provider being called again, provided it carries the same request
    fingerprint and comes from the same user. Anything else is a conflict.
    """
    if idempotency_key is None:
        job = await run_generation(
            session,
            tenant=tenant,
            mode=mode,
            task=task,
            prompt=prompt,
            model_ids=model_ids,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            admission=admission,
        )
        return GenerationSubmission(job=job, replayed=False)

    brand_id = tenant.brand_id
    if brand_id is None:
        raise SelectionError("A brand is required for generation.")
    request_fields: dict[str, Any] = {
        "task": task,
        "mode": mode,
        "prompt": prompt,
        "model_ids": model_ids,
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
    }
    fingerprint = idem.request_fingerprint(**request_fields)
    key_label = idem.key_digest(idempotency_key)

    # Read first, so a retry is answered from the stored job even if the catalog
    # has changed since (the unique index below remains the correctness mechanism).
    existing = await _find_keyed_job(session, tenant=tenant, key=idempotency_key)
    if existing is not None:
        return _replay_or_conflict(
            existing, tenant=tenant, fingerprint=fingerprint, key_label=key_label
        )

    plan = plan_selection(
        mode=mode,
        task=task,
        model_ids=model_ids,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
    )
    # CS-4.3.3 — resolved in its own session, before the claim transaction.
    period = await billing_reservation.resolve_creative_period(tenant.organization_id)
    for _ in range(_CLAIM_ATTEMPTS):
        job_id = uuid.uuid4()
        params = _job_params(plan, aspect_ratio=aspect_ratio, resolution=resolution)
        params["request"] = idem.stored_request(**request_fields)
        created = await _insert_keyed_job(
            session,
            job_id=job_id,
            tenant=tenant,
            plan=plan,
            mode=mode,
            task=task,
            prompt=prompt,
            params=params,
            key=idempotency_key,
            fingerprint=fingerprint,
        )
        if created:
            # Only the request that actually created the job reserves and is
            # admitted (replays and same-key race losers never do). A rejection
            # rolls the job back, so a same-key loser blocked on the unique index
            # proceeds and is reserved/admitted or rejected the same way.
            await _reserve_or_rollback(
                session, tenant=tenant, job_id=job_id, quantity=len(plan.models), period=period
            )
            await _admit_or_rollback(session, admission)
        # T0 — committed before any provider call (owner) or before reading the
        # winner (loser). A loser's INSERT waited for the winner to commit or abort.
        await session.commit()
        if created:
            job = await session.get(CreativeGenerationJob, job_id)
            if job is None:  # pragma: no cover - committed in this very session
                raise RuntimeError("The new generation job could not be loaded.")
            log.info("gateway.idempotency.created", job_id=str(job_id), key=key_label)
            ref = _JobRef(id=job_id, organization_id=tenant.organization_id, brand_id=brand_id)
            await _execute_job(
                session,
                ref,
                job,
                plan,
                tenant=tenant,
                task=task,
                prompt=prompt,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
            )
            return GenerationSubmission(job=job, replayed=False)
        existing = await _find_keyed_job(session, tenant=tenant, key=idempotency_key)
        if existing is not None:
            return _replay_or_conflict(
                existing, tenant=tenant, fingerprint=fingerprint, key_label=key_label
            )
        log.warning("gateway.idempotency.winner_vanished", key=key_label)
    raise RuntimeError("The idempotency key could not be resolved. Please try again.")


async def _find_keyed_job(
    session: AsyncSession, *, tenant: TenantContext, key: str
) -> CreativeGenerationJob | None:
    """The job bound to ``key`` in this tenant's (organization, brand) scope only.
    Never loads ``params`` (it can hold a transient recovery capture)."""
    await _rls.set_org_context(session, organization_id=tenant.organization_id)
    return (
        await session.execute(
            select(CreativeGenerationJob)
            .options(defer(CreativeGenerationJob.params))
            .where(
                CreativeGenerationJob.organization_id == tenant.organization_id,
                CreativeGenerationJob.brand_id == tenant.brand_id,
                CreativeGenerationJob.idempotency_key == key,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _insert_keyed_job(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    tenant: TenantContext,
    plan: SelectionPlan,
    mode: str,
    task: str,
    prompt: str,
    params: dict[str, Any],
    key: str,
    fingerprint: str,
) -> bool:
    """Atomic claim of ``key``: True iff this call inserted the job. On conflict the
    row is NOT returned (``DO NOTHING``), so the caller re-reads it."""
    stmt = (
        pg_insert(CreativeGenerationJob)
        .values(
            id=job_id,
            organization_id=tenant.organization_id,
            brand_id=tenant.brand_id,
            user_id=tenant.user_id,
            mode=mode,
            task=task,
            status=JOB_RUNNING,
            prompt=prompt,
            params=params,
            explanation=plan.explanation,
            results=[_new_row(job_id, model) for model in plan.models],
            attempt_count=0,
            idempotency_key=key,
            request_fingerprint=fingerprint,
        )
        .on_conflict_do_nothing(
            index_elements=["organization_id", "brand_id", "idempotency_key"],
            index_where=text("idempotency_key IS NOT NULL"),
        )
        .returning(CreativeGenerationJob.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


def _replay_or_conflict(
    job: CreativeGenerationJob, *, tenant: TenantContext, fingerprint: str, key_label: str
) -> GenerationSubmission:
    """Return the existing job (read-only — never re-executed) or refuse."""
    if job.user_id != tenant.user_id or job.request_fingerprint != fingerprint:
        log.warning(
            "gateway.idempotency.conflict",
            key=key_label,
            reason="user" if job.user_id != tenant.user_id else "fingerprint",
        )
        raise IdempotencyConflictError(_CONFLICT_MESSAGE)
    log.info("gateway.idempotency.replayed", job_id=str(job.id), status=job.status, key=key_label)
    return GenerationSubmission(job=job, replayed=True)


async def _run_operation(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    model: ModelCapability,
    storage: StorageBackend,
    *,
    task: str,
    prompt: str,
    aspect_ratio: str,
    resolution: str | None,
) -> None:
    model_id = model.model_id
    # T1 — claim: exactly one caller moves `prepared` → `provider_started`.
    await _lock(session, ref, job)
    row = _row(job, model_id)
    if row is None or phase_of(row) != PHASE_PREPARED:
        await session.commit()
        log.warning("gateway.operation.claim_lost", job_id=str(ref.id), model=model_id)
        return
    if task != "image.generate":
        _set_row(
            job,
            model_id,
            phase=PHASE_PROVIDER_FAILED,
            error=_MSG_NO_EXECUTOR,
            error_code="no_executor",
            accounting=ACCT_NOT_APPLICABLE,
        )
        await _sync_reservation(session, job)  # never reached a provider → release
        await session.commit()
        return
    op_id = str(row["op_id"])
    _set_row(job, model_id, phase=PHASE_PROVIDER_STARTED, provider_started_at=_iso(_now()))
    job.attempt_count = (job.attempt_count or 0) + 1
    await session.commit()

    # Provider call — no transaction or row lock is held across it. The scope
    # makes the adapter's idempotency key stable for this (job, model) operation.
    outcome: GenerationOutput | GenerationError
    with generation_idempotency_scope(op_id):
        try:
            outcome = await generate_image(
                model, prompt=prompt, aspect_ratio=aspect_ratio, resolution=resolution
            )
        except GenerationError as exc:
            outcome = exc
        except Exception as exc:  # cannot prove nothing was sent
            log.error(
                "gateway.provider_call.crashed",
                job_id=str(ref.id),
                model=model_id,
                error_type=type(exc).__name__,
            )
            outcome = GenerationOutcomeUnknownError(_MSG_EXECUTOR_CRASH, code="executor_crash")

    if isinstance(outcome, GenerationOutput):
        captured = await _record_success(session, ref, job, model_id, outcome, storage)
        if not captured:
            return
        await _store(
            session,
            ref,
            job,
            model_id,
            storage,
            outcome.image_bytes,
            outcome.mime,
            attempts_now=_STORAGE_INLINE_ATTEMPTS,
        )
        await _account(session, ref, job, model_id)
    else:
        await _record_failure(session, ref, job, model_id, outcome)


async def _record_failure(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    model_id: str,
    exc: GenerationError,
) -> None:
    await _lock(session, ref, job)
    row = _row(job, model_id)
    if row is None or phase_of(row) != PHASE_PROVIDER_STARTED:
        await session.commit()
        log.error(
            "gateway.provider_outcome.discarded_late",
            job_id=str(ref.id),
            model=model_id,
            outcome=exc.outcome,
        )
        return
    phase = {
        OUTCOME_UNKNOWN: PHASE_PROVIDER_UNKNOWN,
        OUTCOME_UNUSABLE: PHASE_RESULT_UNUSABLE,
    }.get(exc.outcome, PHASE_PROVIDER_FAILED)
    _set_row(
        job,
        model_id,
        phase=phase,
        error=str(exc)[:240],
        error_code=exc.code,
        provider_attempts=exc.provider_attempts,
        usage_tokens=exc.usage_tokens,
        accounting=ACCT_NOT_APPLICABLE,
    )
    # failed → release (no generation) · unknown → retain · unusable → consume
    await _sync_reservation(session, job)
    await session.commit()


async def _record_success(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    model_id: str,
    output: GenerationOutput,
    storage: StorageBackend,
) -> bool:
    """T2 — record the provider success, its usage and a durable capture in ONE
    commit, before storage or accounting run. Returns True when recorded."""
    data = output.image_bytes
    digest = hashlib.sha256(data).hexdigest()
    durable = len(data) <= _CAPTURE_MAX_BYTES
    grace = _iso(_now() + timedelta(seconds=_RECOVERY_GRACE_S))
    try:
        await _lock(session, ref, job)
        row = _row(job, model_id)
        if row is None or phase_of(row) != PHASE_PROVIDER_STARTED:
            await session.commit()
            log.error(
                "gateway.provider_result.discarded_late",
                job_id=str(ref.id),
                model=model_id,
                usage_tokens=output.usage_tokens,
            )
            return False
        _set_row(
            job,
            model_id,
            phase=PHASE_STORAGE_PENDING,
            provider=output.provider,
            error=None,
            error_code=None,
            duration_ms=output.duration_ms,
            cost_cents=output.cost_cents,
            usage_tokens=output.usage_tokens,
            width=output.width,
            height=output.height,
            mime_type=output.mime,
            provider_request_id=output.provider_request_id,
            provider_attempts=output.provider_attempts,
            accounting=ACCT_PENDING if output.cost_cents is not None else ACCT_NOT_APPLICABLE,
            image_sha256=digest,
            image_bytes=len(data),
            result_captured=durable,
            storage_next_retry_at=grace,
            accounting_next_retry_at=grace,
        )
        if durable:
            _put_capture(job, model_id, data, output.mime, digest)
        # The provider returned an image: consume the reservation in the SAME
        # commit as the durable capture — a later storage failure never frees it.
        await _sync_reservation(session, job)
        await session.commit()
    except Exception as exc:
        # The provider succeeded but nothing could be recorded (database
        # unavailable). Last resort: write the bytes to their deterministic key
        # so an operator can reconcile, and fail loudly — never re-generate.
        await _safe_rollback(session)
        stored_ref, _ = _try_put(storage, _storage_key(ref, model_id), data, output.mime)
        log.error(
            "gateway.provider_result.unrecorded",
            job_id=str(ref.id),
            model=model_id,
            usage_tokens=output.usage_tokens,
            stored=stored_ref is not None,
            error_type=type(exc).__name__,
        )
        raise GatewayPersistenceError(
            "The image was generated but could not be recorded. It has been flagged for recovery."
        ) from None
    log.info(
        "gateway.provider_result.captured",
        job_id=str(ref.id),
        model=model_id,
        durable=durable,
        bytes=len(data),
        usage_tokens=output.usage_tokens,
    )
    return True


async def _store(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    model_id: str,
    storage: StorageBackend,
    data: bytes,
    mime: str,
    *,
    attempts_now: int,
) -> bool:
    """Write the image to its deterministic key (an idempotent overwrite), then
    record the outcome under the row lock. Returns True once the row is stored."""
    key = _storage_key(ref, model_id)
    stored_ref: StorageRef | None = None
    error_type: str | None = None
    tries = 0
    for attempt in range(1, max(1, attempts_now) + 1):
        tries = attempt
        stored_ref, error_type = _try_put(storage, key, data, mime)
        if stored_ref is not None:
            break
        if attempt < attempts_now:
            await _sleep(_STORAGE_INLINE_BACKOFF_S * attempt)

    await _lock(session, ref, job)
    row = _row(job, model_id)
    if row is None or phase_of(row) != PHASE_STORAGE_PENDING:
        await session.commit()  # a concurrent recovery already settled it
        return row is not None and phase_of(row) == PHASE_STORED
    total = int(row.get("storage_attempts") or 0) + tries
    if stored_ref is not None:
        _set_row(
            job,
            model_id,
            phase=PHASE_STORED,
            error=None,
            storage_backend=stored_ref.backend,
            storage_key=stored_ref.key,
            storage_attempts=total,
            last_storage_error=None,
            storage_next_retry_at=None,
        )
        _drop_capture(job, model_id)
        await _sync_reservation(session, job)
        await session.commit()
        log.info("gateway.storage.stored", job_id=str(ref.id), model=model_id, attempts=total)
        return True
    if not row.get("result_captured"):
        _set_row(
            job,
            model_id,
            phase=PHASE_RESULT_LOST,
            error=_MSG_RESULT_LOST,
            error_code="result_lost",
            storage_attempts=total,
            last_storage_error=error_type,
        )
        await _sync_reservation(session, job)
        await session.commit()
        log.error(
            "gateway.storage.result_lost",
            job_id=str(ref.id),
            model=model_id,
            usage_tokens=row.get("usage_tokens"),
            error_type=error_type,
        )
        return False
    exhausted = total >= _RECOVERY_MAX_ATTEMPTS
    _set_row(
        job,
        model_id,
        error=_MSG_STORAGE_PENDING,
        storage_attempts=total,
        last_storage_error=error_type,
        storage_exhausted=exhausted,
        storage_next_retry_at=_iso(_now() + _recovery_backoff(total)),
    )
    await session.commit()
    log.warning(
        "gateway.storage.pending",
        job_id=str(ref.id),
        model=model_id,
        attempts=total,
        error_type=error_type,
    )
    if exhausted:
        log.error(
            "gateway.recovery.exhausted",
            job_id=str(ref.id),
            model=model_id,
            step="storage",
            attempts=total,
        )
    return False


async def _account(
    session: AsyncSession, ref: _JobRef, job: CreativeGenerationJob, model_id: str
) -> bool:
    """Record the cost event and flip ``accounting`` to recorded in ONE locked
    transaction, so a repeat can never double-count. Returns True when settled."""
    await _lock(session, ref, job)
    row = _row(job, model_id)
    if row is None or row.get("accounting") != ACCT_PENDING:
        await session.commit()
        return True
    attempts = int(row.get("accounting_attempts") or 0) + 1
    cost_cents = int(row["cost_cents"])
    try:
        await record_cost(
            session,
            organization_id=ref.organization_id,
            brand_id=ref.brand_id,
            stage="gateway.image",
            provider=str(row["provider"]),
            cost_cents=cost_cents,
            media_type="image",
            units=1,
            unit_cost_cents=float(cost_cents),
            duration_ms=row.get("duration_ms"),
        )
        _set_row(
            job,
            model_id,
            accounting=ACCT_RECORDED,
            accounting_attempts=attempts,
            last_accounting_error=None,
            accounting_next_retry_at=None,
        )
        await session.commit()
    except Exception as exc:
        error_type = type(exc).__name__
        await _safe_rollback(session)
        await _lock(session, ref, job)
        row = _row(job, model_id)
        if row is None or row.get("accounting") != ACCT_PENDING:
            await session.commit()
            return row is not None
        exhausted = attempts >= _RECOVERY_MAX_ATTEMPTS
        _set_row(
            job,
            model_id,
            accounting_attempts=attempts,
            last_accounting_error=error_type,
            accounting_exhausted=exhausted,
            accounting_next_retry_at=_iso(_now() + _recovery_backoff(attempts)),
        )
        await session.commit()
        log.warning(
            "gateway.accounting.pending",
            job_id=str(ref.id),
            model=model_id,
            attempts=attempts,
            error_type=error_type,
        )
        if exhausted:
            log.error(
                "gateway.recovery.exhausted",
                job_id=str(ref.id),
                model=model_id,
                step="accounting",
                attempts=attempts,
            )
        return False
    log.info("gateway.accounting.recorded", job_id=str(ref.id), model=model_id, attempts=attempts)
    return True


async def _finalize(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    *,
    tenant: TenantContext | None = None,
) -> None:
    """Derive the job status from its operations. A terminal job is never
    reopened. The audit event is written once, by the request path."""
    await _lock(session, ref, job)
    rows = [dict(row) for row in job.results or []]
    if job.status not in TERMINAL_JOB_STATUSES:
        status = derive_job_status(rows)
        job.status = status
        if status in (JOB_FAILED, JOB_OUTCOME_UNKNOWN):
            job.error_message = next(
                (row.get("error") for row in rows if row.get("error")), "Generation failed."
            )
        else:
            job.error_message = None
    params = dict(job.params or {})
    if tenant is not None and not params.get("audit_recorded") and job.status != JOB_RUNNING:
        audit_status, error_class = _audit_status(job.status)
        await record_ai_generation(
            session,
            tenant=tenant,
            action_type=ACTION_GENERATE_CREATIVE,
            asset_id=ref.id,
            model_used=",".join(str(row["model_id"]) for row in rows),
            generation_status=audit_status,
            error_class=error_class,
            metadata={
                "gateway": True,
                "mode": job.mode,
                "task": job.task,
                "providers": [row.get("provider") for row in rows],
                "job_status": job.status,
            },
        )
        params["audit_recorded"] = True
        job.params = params
    final_status = job.status
    await session.commit()
    log.info("gateway.job.status", job_id=str(ref.id), status=final_status)


# --------------------------------------------------------------------------
#  Recovery — NEVER calls the provider.
# --------------------------------------------------------------------------
async def _recover(
    session: AsyncSession,
    ref: _JobRef,
    job: CreativeGenerationJob,
    *,
    now: datetime,
    manual: bool,
    storage: StorageBackend | None = None,
) -> dict[str, int]:
    report = {"abandoned": 0, "storage_recovered": 0, "accounting_recovered": 0, "pending": 0}
    await _lock(session, ref, job)
    if job.status in TERMINAL_JOB_STATUSES:
        await session.commit()
        return report
    stale = timedelta(seconds=_PROVIDER_STALE_S)
    for row in [dict(r) for r in job.results or []]:
        model_id = str(row["model_id"])
        phase = phase_of(row)
        at = _parse(row.get("phase_at"))
        if at is None or now - at < stale:
            continue
        if phase == PHASE_PROVIDER_STARTED:
            _set_row(
                job,
                model_id,
                phase=PHASE_PROVIDER_UNKNOWN,
                error=_MSG_ABANDONED_IN_FLIGHT,
                error_code="abandoned_in_flight",
                accounting=ACCT_NOT_APPLICABLE,
            )
            log.warning(
                "gateway.provider_call.outcome_unknown",
                job_id=str(ref.id),
                model=model_id,
                code="abandoned_in_flight",
            )
            report["abandoned"] += 1
        elif phase == PHASE_PREPARED:
            _set_row(
                job,
                model_id,
                phase=PHASE_PROVIDER_FAILED,
                error=_MSG_ABANDONED_BEFORE_CALL,
                error_code="abandoned_before_call",
                accounting=ACCT_NOT_APPLICABLE,
            )
            report["abandoned"] += 1
        elif phase == PHASE_STORAGE_PENDING and not row.get("result_captured"):
            _set_row(
                job,
                model_id,
                phase=PHASE_RESULT_LOST,
                error=_MSG_RESULT_LOST,
                error_code="result_lost",
            )
            log.error(
                "gateway.storage.result_lost",
                job_id=str(ref.id),
                model=model_id,
                usage_tokens=row.get("usage_tokens"),
                error_type="abandoned",
            )
            report["abandoned"] += 1
    # abandoned in flight → retain · abandoned before the call → release
    await _sync_reservation(session, job)
    await session.commit()

    def _eligible(row: dict[str, Any], exhausted_flag: str, due_field: str) -> bool:
        return manual or (not row.get(exhausted_flag) and _due(row, due_field, now))

    for row in [dict(r) for r in job.results or []]:
        model_id = str(row["model_id"])
        if phase_of(row) != PHASE_STORAGE_PENDING or not row.get("result_captured"):
            continue
        if not _eligible(row, "storage_exhausted", "storage_next_retry_at"):
            report["pending"] += 1
            continue
        captured = _get_capture(job, model_id)
        if captured is None:
            await _lock(session, ref, job)
            if (current := _row(job, model_id)) and phase_of(current) == PHASE_STORAGE_PENDING:
                _set_row(
                    job, model_id, storage_exhausted=True, last_storage_error="capture_invalid"
                )
            await session.commit()
            log.error(
                "gateway.recovery.exhausted",
                job_id=str(ref.id),
                model=model_id,
                step="storage",
                reason="capture_invalid",
            )
            report["pending"] += 1
            continue
        data, mime = captured
        if await _store(
            session,
            ref,
            job,
            model_id,
            storage or get_storage_backend(),
            data,
            mime,
            attempts_now=1,
        ):
            report["storage_recovered"] += 1
            log.info("gateway.storage.recovered", job_id=str(ref.id), model=model_id)
        else:
            report["pending"] += 1

    for row in [dict(r) for r in job.results or []]:
        model_id = str(row["model_id"])
        if row.get("accounting") != ACCT_PENDING:
            continue
        if not _eligible(row, "accounting_exhausted", "accounting_next_retry_at"):
            report["pending"] += 1
            continue
        if await _account(session, ref, job, model_id):
            report["accounting_recovered"] += 1
            log.info("gateway.accounting.recovered", job_id=str(ref.id), model=model_id)
        else:
            report["pending"] += 1

    await _finalize(session, ref, job)
    return report


async def recover_job(
    session: AsyncSession, *, tenant: TenantContext, job_id: uuid.UUID
) -> CreativeGenerationJob | None:
    """User/operator-triggered recovery of ONE job, strictly tenant-scoped.

    Retries storage (from the durable capture) and accounting immediately — also
    for rows the automatic sweep has given up on — but never calls the provider,
    never touches a terminal job, and is safe to repeat."""
    job = (
        await session.execute(
            select(CreativeGenerationJob).where(
                CreativeGenerationJob.id == job_id,
                CreativeGenerationJob.brand_id == tenant.brand_id,
                CreativeGenerationJob.organization_id == tenant.organization_id,
            )
        )
    ).scalar_one_or_none()
    if job is None:
        return None
    ref = _JobRef(id=job.id, organization_id=job.organization_id, brand_id=job.brand_id)
    await session.commit()
    await _recover(session, ref, job, now=_now(), manual=True)
    await session.refresh(job)
    return job


async def sweep_recoverable_jobs(
    session: AsyncSession, *, now: datetime | None = None, batch: int = _SWEEP_BATCH
) -> dict[str, int]:
    """Bounded maintenance sweep (worker cron): settles abandoned in-flight
    operations (status only) and retries due storage/accounting from captured
    results, per job, under that job's own org RLS context. Never calls the
    provider; never reopens a terminal job; skips exhausted rows."""
    at = now or _now()
    candidates = (
        await session.execute(
            select(
                CreativeGenerationJob.id,
                CreativeGenerationJob.organization_id,
                CreativeGenerationJob.brand_id,
            )
            .where(CreativeGenerationJob.status.in_((JOB_RUNNING, JOB_RECOVERING)))
            .order_by(CreativeGenerationJob.updated_at.asc())
            .limit(max(1, batch))
        )
    ).all()
    await session.commit()
    totals = {
        "jobs": 0,
        "abandoned": 0,
        "storage_recovered": 0,
        "accounting_recovered": 0,
        "pending": 0,
        "errors": 0,
    }
    storage = get_storage_backend() if candidates else None
    for job_id, org_id, brand_id in candidates:
        ref = _JobRef(id=job_id, organization_id=org_id, brand_id=brand_id)
        try:
            await _rls.set_org_context(session, organization_id=org_id)
            job = await session.get(CreativeGenerationJob, job_id)
            if job is None:
                await session.commit()
                continue
            report = await _recover(session, ref, job, now=at, manual=False, storage=storage)
        except Exception as exc:  # one bad job never stops the sweep
            await _safe_rollback(session)
            totals["errors"] += 1
            log.warning(
                "gateway.recovery.sweep_failed", job_id=str(job_id), error_type=type(exc).__name__
            )
            continue
        totals["jobs"] += 1
        for key, value in report.items():
            totals[key] += value
    if any(totals[k] for k in ("abandoned", "storage_recovered", "accounting_recovered", "errors")):
        log.info("gateway.recovery.swept", **totals)
    return totals


# --------------------------------------------------------------------------
#  Read paths — the transient capture payload is never loaded.
# --------------------------------------------------------------------------
async def get_job(
    session: AsyncSession, *, tenant: TenantContext, job_id: uuid.UUID
) -> CreativeGenerationJob | None:
    return (
        await session.execute(
            select(CreativeGenerationJob)
            .options(defer(CreativeGenerationJob.params))
            .where(
                CreativeGenerationJob.id == job_id,
                CreativeGenerationJob.brand_id == tenant.brand_id,
                CreativeGenerationJob.organization_id == tenant.organization_id,
            )
        )
    ).scalar_one_or_none()


async def list_jobs(
    session: AsyncSession, *, tenant: TenantContext, limit: int = 20
) -> list[CreativeGenerationJob]:
    """Recent generation jobs for the active brand (most recent first). Strictly
    tenant-scoped by organization + brand — never leaks another tenant's history."""
    limit = max(1, min(limit, 100))
    rows = await session.execute(
        select(CreativeGenerationJob)
        .options(defer(CreativeGenerationJob.params))
        .where(
            CreativeGenerationJob.brand_id == tenant.brand_id,
            CreativeGenerationJob.organization_id == tenant.organization_id,
        )
        .order_by(CreativeGenerationJob.created_at.desc())
        .limit(limit)
    )
    return list(rows.scalars().all())


__all__ = [
    "GatewayPersistenceError",
    "GenerationSubmission",
    "IdempotencyConflictError",
    "SelectionError",
    "derive_job_status",
    "get_job",
    "list_jobs",
    "phase_of",
    "recover_job",
    "run_generation",
    "submit_generation",
    "sweep_recoverable_jobs",
]
