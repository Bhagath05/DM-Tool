from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.ads import service
from aicmo.modules.ads.generation_executor import AD_JOB_KIND
from aicmo.modules.ads.schemas import (
    GenerateAdRequest,
    GeneratedAdList,
    GeneratedAdResponse,
    UpdateAdRequest,
)
from aicmo.modules.generation import service as generation_service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.queue.deps import get_arq_pool
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission

router = APIRouter(prefix="/ads", tags=["ads"])

_QUEUE_UNAVAILABLE = "Ad generation is temporarily unavailable. Please try again shortly."


@router.post(
    "/generate",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_ad(
    payload: GenerateAdRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.create")),
    pool: Any = Depends(get_arq_pool),
) -> GenerationJobResponse:
    """P0-2B — enqueue ad generation on the ARQ worker; return a job id.

    The LLM text + the companion image render run in the worker (never in this
    request, never a synchronous/in-process fallback). The client polls
    GET /api/v1/jobs/{id} and, once completed, fetches the ad via
    GET /api/v1/ads/{result_content_id}; the job's result_summary carries the
    image-render status.
    """
    # Authorize + validate input + RBAC-scoped ownership + quota BEFORE enqueue.
    await service.validate_generation_request(session, tenant=tenant, payload=payload)

    # Queue unavailable → explicit 503. Never a synchronous/in-process fallback,
    # never a queued job we can't process.
    if pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    idempotency_key = (request.headers.get("X-Idempotency-Key") or "").strip() or None
    # P0-4F.17E.3: atomic quota reservation + job creation (F-4).
    from aicmo.modules.billing import reservation as billing_reservation

    job, reused = await billing_reservation.reserve_and_create_job(
        session,
        tenant=tenant,
        kind=AD_JOB_KIND,
        request_payload=payload.model_dump(mode="json"),
        idempotency_key=idempotency_key,
    )
    await session.commit()

    if not reused and not await generation_service.safe_enqueue(
        pool, job_id=job.id, tenant=tenant
    ):
        # P0-4F.17E.1: safe_enqueue catches transport exceptions (not just None);
        # the queue-recovery sweeper re-dispatches any job orphaned by a crash or
        # a lost Redis message (F-1).
        await generation_service.mark_enqueue_failed(session, job_id=job.id)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    return GenerationJobResponse.model_validate(job)


@router.get("", response_model=GeneratedAdList)
async def list_ads(
    saved_only: bool = Query(default=False),
    ad_type: str | None = Query(default=None),
    objective: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> GeneratedAdList:
    items = await service.list_ads(
        session,
        tenant=tenant,
        saved_only=saved_only,
        ad_type=ad_type,
        objective=objective,
        limit=limit,
    )
    return GeneratedAdList(items=items)


@router.get("/{ad_id}", response_model=GeneratedAdResponse)
async def get_ad(
    ad_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> GeneratedAdResponse:
    return await service.get_one(session, tenant=tenant, ad_id=ad_id)


@router.patch("/{ad_id}", response_model=GeneratedAdResponse)
async def update_ad(
    ad_id: uuid.UUID,
    payload: UpdateAdRequest,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.edit")),
) -> GeneratedAdResponse:
    return await service.set_saved(
        session,
        tenant=tenant,
        ad_id=ad_id,
        is_saved=payload.is_saved,
    )


@router.delete("/{ad_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_ad(
    ad_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.delete")),
) -> None:
    await service.delete_ad(session, tenant=tenant, ad_id=ad_id)
