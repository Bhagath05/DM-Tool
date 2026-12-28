"""Creative Model Gateway HTTP API. Credentials never leave the server."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

import structlog

from aicmo.config import get_settings
from aicmo.db.session import get_db
from aicmo.modules.billing import reservation as billing_reservation
from aicmo.modules.creative.gateway import idempotency as idem
from aicmo.modules.creative.gateway import service
from aicmo.modules.creative.gateway import user_rate_limit
from aicmo.modules.creative.gateway.registry import catalog
from aicmo.modules.creative.gateway.schemas import (
    GatewayErrorResponse,
    GenerateRequest,
    GenerationSubmitResponse,
    JobList,
    JobResponse,
    ModelResult,
    ModelView,
)
from aicmo.modules.creative.gateway.selection import SelectionError
from aicmo.modules.creative.storage.base import StorageRef
from aicmo.modules.creative.storage.registry import get_storage_backend
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission

log = structlog.get_logger()

router = APIRouter(prefix="/creative/gateway", tags=["creative-gateway"])

_RequireRead = require_permission("content.read")
_RequireCreate = require_permission("content.create")


def _require_studio() -> None:
    if not get_settings().studio_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The Creative Studio isn't enabled yet.",
        )


def _signed_image_url(row: dict) -> str | None:
    """Short-lived signed URL for a succeeded result, from the stored
    (backend, key). Never raises into the response — on any signing problem the
    caller just shows no preview rather than a 500."""
    if row.get("status") != "succeeded":
        return None
    ref = StorageRef.from_parts(row.get("storage_backend"), row.get("storage_key"))
    if ref is None:
        return None
    try:
        return get_storage_backend().signed_url(ref)
    except Exception as exc:  # pragma: no cover - defensive; signing is best-effort
        log.warning("gateway.signed_url_failed", error=str(exc)[:160])
        return None


def _job_out(job) -> JobResponse:
    rows = job.results or []
    results: list[ModelResult] = []
    for row in rows:
        result = ModelResult.model_validate(row)
        result.image_url = _signed_image_url(row)
        results.append(result)
    return JobResponse(
        id=job.id,
        mode=job.mode,
        task=job.task,
        status=job.status,
        explanation=job.explanation,
        results=results,
        error_message=job.error_message,
        created_at=getattr(job, "created_at", None),
    )


@router.get("/models", response_model=list[ModelView])
async def list_models(
    _tenant: Annotated[TenantContext, Depends(_RequireRead)],
) -> list[ModelView]:
    _require_studio()
    return [
        ModelView(
            model_id=model.model_id,
            provider=model.provider,
            task=model.task,
            display_name=model.display_name,
            output_kind=model.output_kind,
            available=model.available(),
            verified=model.verified and model.configured(),
            aspect_ratios=list(model.aspect_ratios),
            resolutions=list(model.resolutions),
            cost_cents=model.cost_cents if model.available() else None,
            cost_unit=model.cost_unit if model.available() else None,
            unavailable_reason=None if model.available() else model.unavailable_reason,
        )
        for model in catalog()
    ]


@router.get("/generations", response_model=JobList)
async def list_generations(
    tenant: Annotated[TenantContext, Depends(_RequireRead)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JobList:
    """Recent generation history for the active brand (tenant-scoped)."""
    _require_studio()
    jobs = await service.list_jobs(session, tenant=tenant, limit=20)
    return JobList(items=[_job_out(job) for job in jobs])


# CS-4.1b.3 — how long a client should wait before polling a job that is still
# running. A generation takes ~15-20 s; 2 s keeps polling light but responsive.
POLL_RETRY_AFTER_S = 2


def _poll_path(request: Request, job_id: uuid.UUID) -> str:
    """Relative URL of the tenant-scoped `GET /generations/{job_id}` route, resolved
    from the app's own routing (mount prefix + any ASGI root_path) — never guessed.
    Relative on purpose: behind the hosting proxy the request scheme/host may not be
    the public ones, and RFC 9110 allows a relative `Location`."""
    path = request.app.url_path_for("read_generation", job_id=str(job_id))
    return f"{request.scope.get('root_path', '')}{path}"


def _submission_out(job, *, replayed: bool) -> GenerationSubmitResponse:
    return GenerationSubmitResponse(**_job_out(job).model_dump(), replayed=replayed)


_POLL_HEADERS = {
    "Location": {
        "description": "Relative URL of `GET …/generations/{job_id}` to poll.",
        "schema": {"type": "string"},
    },
    "Retry-After": {
        "description": "Seconds to wait before polling.",
        "schema": {"type": "integer"},
    },
}


@router.post(
    "/generations",
    response_model=GenerationSubmitResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Created: this request created (and ran) the job. `replayed=false`."},
        200: {
            "model": GenerationSubmitResponse,
            "description": "Idempotent replay: the existing job for this key has settled "
            "(succeeded, partial, failed, outcome unknown, or still saving). `replayed=true`.",
        },
        202: {
            "model": GenerationSubmitResponse,
            "description": "Idempotent replay: the existing job for this key is still "
            "running. Poll `Location` after `Retry-After` seconds. `replayed=true`.",
            "headers": _POLL_HEADERS,
        },
        400: {
            "model": GatewayErrorResponse,
            "description": "Unusable Idempotency-Key / X-Idempotency-Key header.",
        },
        409: {
            "description": "No verified model for these settings (`{detail}`), or the key "
            "belongs to a different request or user (`{detail, code: idempotency_key_reused}`).",
        },
        429: {
            "description": "Rate limited (`{detail, scope}`): `gen` = per-IP generation "
            "limit, `gen_user` = per-user limit on NEW generations, `image_daily` = the "
            "daily image-generation limit (`code: daily_image_limit_reached`, with `limit` "
            "and `resets_at`, UTC midnight). Retry after `Retry-After` seconds. No job "
            "was created.",
            "headers": {"Retry-After": {"schema": {"type": "string"}}},
        },
        402: {
            "description": "`{detail, code: org_budget_unverifiable}`: an organization "
            "spending limit is configured but image costs can't be verified yet. No job "
            "was created.",
        },
        503: {
            "description": "The rate limiter (or the database) is unavailable. No job was "
            "created and no provider was called; safe to retry with the same key.",
        },
    },
)
async def create_generation(
    payload: GenerateRequest,
    request: Request,
    response: Response,
    tenant: Annotated[TenantContext, Depends(_RequireCreate)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GenerationSubmitResponse | JSONResponse:
    _require_studio()
    # CS-4.1b.2 — validated only after authentication + `content.create`, so an
    # unauthorized caller learns nothing about keys.
    try:
        idempotency_key = idem.resolve_idempotency_key(
            request.headers.getlist(idem.PRIMARY_HEADER),
            request.headers.getlist(idem.COMPAT_HEADER),
        )
    except idem.IdempotencyKeyError as exc:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc), "code": exc.code},
        )
    if idempotency_key is None:
        # Keys are optional until every client sends one (CS-4.1b.4); this event
        # measures how many requests still arrive without one.
        log.info("gateway.idempotency.keyless_request")
    # CS-4.3.1 — per-user limit, keyed on the authenticated user (never a header).
    # The service calls it only when this request actually creates a job, so
    # replays and same-key race losers are not charged.
    user_uuid = tenant.user_uuid

    async def admit_new_generation() -> None:
        await user_rate_limit.enforce_user_generation_rate(user_uuid)

    try:
        submission = await service.submit_generation(
            session,
            tenant=tenant,
            mode=payload.mode,
            task=payload.task,
            prompt=payload.prompt,
            model_ids=payload.model_ids,
            aspect_ratio=payload.aspect_ratio,
            resolution=payload.resolution,
            idempotency_key=idempotency_key,
            admission=admit_new_generation,
        )
    except billing_reservation.DailyImageLimitError as exc:
        # CS-4.3.3 — no job and no provider call. Only the caller's own limit and
        # reset time are disclosed (no counts, no other tenants' usage).
        retry_after = max(1, math.ceil((exc.resets_at - datetime.now(UTC)).total_seconds()))
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "detail": str(exc),
                "scope": "image_daily",
                "code": "daily_image_limit_reached",
                "limit": exc.limit,
                "resets_at": exc.resets_at.isoformat(),
            },
            headers={"Retry-After": str(retry_after)},
        )
    except billing_reservation.OrgBudgetUnverifiableError as exc:
        return JSONResponse(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            content={"detail": str(exc), "code": "org_budget_unverifiable"},
        )
    except billing_reservation.ReservationUnavailableError:
        # Fail closed: the reservation could not be evaluated or recorded.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image generation is temporarily unavailable. Please try again shortly.",
        ) from None
    except user_rate_limit.UserRateLimitedError as exc:
        # Same contract as the per-IP middleware's 429.
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": str(exc), "scope": user_rate_limit.SCOPE},
            headers={"Retry-After": "60"},
        )
    except user_rate_limit.RateLimiterUnavailableError:
        # Fail closed: no job was created and no provider was called.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Image generation is temporarily unavailable. Please try again shortly.",
        ) from None
    except SelectionError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.IdempotencyConflictError as exc:
        # Generic on purpose: no job id, status, prompt or owner.
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "idempotency_key_reused"},
        )
    except service.GatewayPersistenceError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    job = submission.job
    if submission.replayed:
        if job.status == service.JOB_RUNNING:
            # Only a still-running job needs polling; settled replays (200) and
            # created jobs (201) already carry the final state.
            response.status_code = status.HTTP_202_ACCEPTED
            response.headers["Location"] = _poll_path(request, job.id)
            response.headers["Retry-After"] = str(POLL_RETRY_AFTER_S)
        else:
            response.status_code = status.HTTP_200_OK
    return _submission_out(job, replayed=submission.replayed)


@router.post("/generations/{job_id}/recover", response_model=JobResponse)
async def recover_generation(
    job_id: uuid.UUID,
    tenant: Annotated[TenantContext, Depends(_RequireCreate)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JobResponse:
    """Retry saving / accounting for an already-generated result. Never calls the
    image provider again, so it can never cause a second paid generation."""
    _require_studio()
    job = await service.recover_job(session, tenant=tenant, job_id=job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Generation job not found.")
    return _job_out(job)


@router.get("/generations/{job_id}", response_model=JobResponse)
async def read_generation(
    job_id: uuid.UUID,
    tenant: Annotated[TenantContext, Depends(_RequireRead)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JobResponse:
    _require_studio()
    job = await service.get_job(session, tenant=tenant, job_id=job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Generation job not found.")
    return _job_out(job)
