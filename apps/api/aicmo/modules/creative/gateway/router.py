"""Creative Model Gateway HTTP API. Credentials never leave the server."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

import structlog

from aicmo.config import get_settings
from aicmo.db.session import get_db
from aicmo.modules.creative.gateway import idempotency as idem
from aicmo.modules.creative.gateway import service
from aicmo.modules.creative.gateway.registry import catalog
from aicmo.modules.creative.gateway.schemas import (
    GenerateRequest,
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


@router.post(
    "/generations",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Idempotent replay: the job for this key has finished."},
        202: {"description": "Idempotent replay: the job for this key is still running."},
        400: {"description": "Unusable Idempotency-Key / X-Idempotency-Key header."},
        409: {"description": "No model for these settings, or the key belongs to another request."},
    },
)
async def create_generation(
    payload: GenerateRequest,
    request: Request,
    response: Response,
    tenant: Annotated[TenantContext, Depends(_RequireCreate)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JobResponse | JSONResponse:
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
        )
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
    if submission.replayed:
        response.status_code = (
            status.HTTP_202_ACCEPTED
            if submission.job.status == service.JOB_RUNNING
            else status.HTTP_200_OK
        )
    return _job_out(submission.job)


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
