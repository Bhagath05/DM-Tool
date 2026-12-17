from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.campaigns import service
from aicmo.modules.campaigns.generation_executor import CAMPAIGN_JOB_KIND
from aicmo.modules.campaigns.schemas import (
    CampaignPlanList,
    CampaignPlanResponse,
    GenerateCampaignRequest,
    UpdateCampaignRequest,
)
from aicmo.modules.generation import service as generation_service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.queue.deps import get_arq_pool
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

_QUEUE_UNAVAILABLE = "Campaign generation is temporarily unavailable. Please try again shortly."


@router.post(
    "/generate",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_campaign(
    payload: GenerateCampaignRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("campaign.create")),
    pool: Any = Depends(get_arq_pool),
) -> GenerationJobResponse:
    """P0-2D — enqueue campaign-plan generation on the ARQ worker; return a job id.

    The single LLM call runs in the worker (never in this request, never a
    synchronous or in-process fallback). The client polls GET /api/v1/jobs/{id}
    and, once completed, fetches the plan via GET /api/v1/campaigns/{result_content_id}
    (which rebuilds its per-day share URLs). The synchronous ``service.generate``
    is retained for internal callers (bundles).
    """
    # 1. Authorize + validate input + RBAC-scoped ownership + usage quota — all
    #    BEFORE enqueuing, so a bad/over-quota request fails fast with its usual
    #    4xx instead of a queued job that can't succeed.
    await service.validate_generation_request(session, tenant=tenant, payload=payload)

    # 2. Queue unavailable → fail EXPLICITLY (503). Never fall back to synchronous
    #    generation, and never create a job we can't process.
    if pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    # 3. Idempotency: a client-supplied key dedups accidental double-submits at
    #    the DB (source of truth) — the same active job is reused, so no duplicate
    #    plan or charge.
    idempotency_key = (request.headers.get("X-Idempotency-Key") or "").strip() or None
    # P0-4F.17E.3: atomic quota reservation + job creation (F-4).
    from aicmo.modules.billing import reservation as billing_reservation

    job, reused = await billing_reservation.reserve_and_create_job(
        session,
        tenant=tenant,
        kind=CAMPAIGN_JOB_KIND,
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


@router.get("", response_model=CampaignPlanList)
async def list_campaigns(
    saved_only: bool = Query(default=False),
    campaign_type: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> CampaignPlanList:
    items = await service.list_campaigns(
        session,
        tenant=tenant,
        saved_only=saved_only,
        campaign_type=campaign_type,
        limit=limit,
    )
    return CampaignPlanList(items=items)


@router.get("/{campaign_id}", response_model=CampaignPlanResponse)
async def get_campaign(
    campaign_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> CampaignPlanResponse:
    return await service.get_one(
        session, tenant=tenant, campaign_id=campaign_id
    )


@router.patch("/{campaign_id}", response_model=CampaignPlanResponse)
async def update_campaign(
    campaign_id: uuid.UUID,
    payload: UpdateCampaignRequest,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("campaign.edit")),
) -> CampaignPlanResponse:
    return await service.set_saved(
        session,
        tenant=tenant,
        campaign_id=campaign_id,
        is_saved=payload.is_saved,
    )


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_campaign(
    campaign_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("campaign.delete")),
) -> None:
    await service.delete_campaign(
        session, tenant=tenant, campaign_id=campaign_id
    )
