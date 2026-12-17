from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.generation import service as generation_service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.modules.visuals import render as render_service
from aicmo.modules.visuals import service
from aicmo.modules.visuals.generation_executor import VISUAL_JOB_KIND
from aicmo.modules.visuals.render_schemas import (
    RenderedVisualList,
    RenderedVisualResponse,
    RenderQuotaStatus,
    RenderRequest,
)
from aicmo.modules.visuals.schemas import (
    GeneratedVisualList,
    GeneratedVisualResponse,
    GenerateVisualRequest,
    UpdateVisualRequest,
)
from aicmo.queue.deps import get_arq_pool
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission

router = APIRouter(prefix="/visuals", tags=["visuals"])

_QUEUE_UNAVAILABLE = "Visual generation is temporarily unavailable. Please try again shortly."


@router.post(
    "/generate",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_visual(
    payload: GenerateVisualRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.create")),
    pool: Any = Depends(get_arq_pool),
) -> GenerationJobResponse:
    """P0-2C — enqueue visual generation on the ARQ worker; return a job id.

    The LLM brief + the (strict) image render run in the worker (never in this
    request, never a synchronous/in-process fallback). The client polls
    GET /api/v1/jobs/{id} and, once completed, fetches the visual via
    GET /api/v1/visuals/{result_content_id} (which returns its renders). The
    manual re-render endpoint below stays synchronous and unchanged.
    """
    # Authorize + validate input + RBAC-scoped ownership + quota BEFORE enqueue.
    await service.validate_generation_request(session, tenant=tenant, payload=payload)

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
        kind=VISUAL_JOB_KIND,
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


@router.get("", response_model=GeneratedVisualList)
async def list_visuals(
    saved_only: bool = Query(default=False),
    visual_type: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> GeneratedVisualList:
    items = await service.list_visuals(
        session,
        tenant=tenant,
        saved_only=saved_only,
        visual_type=visual_type,
        limit=limit,
    )
    return GeneratedVisualList(items=items)


# IMPORTANT: declare /render-quota BEFORE /{visual_id} or FastAPI matches
# the UUID-parameterised route first and 422s on "render-quota".
@router.get("/render-quota", response_model=RenderQuotaStatus)
async def get_render_quota(
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> RenderQuotaStatus:
    return await render_service.get_quota(session, brand_id=tenant.brand_id)


@router.get("/{visual_id}", response_model=GeneratedVisualResponse)
async def get_visual(
    visual_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> GeneratedVisualResponse:
    return await service.get_one(session, tenant=tenant, visual_id=visual_id)


@router.patch("/{visual_id}", response_model=GeneratedVisualResponse)
async def update_visual(
    visual_id: uuid.UUID,
    payload: UpdateVisualRequest,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.edit")),
) -> GeneratedVisualResponse:
    return await service.set_saved(
        session,
        tenant=tenant,
        visual_id=visual_id,
        is_saved=payload.is_saved,
    )


@router.delete("/{visual_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_visual(
    visual_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.delete")),
) -> None:
    await service.delete_visual(session, tenant=tenant, visual_id=visual_id)


# ---------- Phase 4-A: render endpoints ----------


@router.post(
    "/{visual_id}/render",
    response_model=RenderedVisualResponse,
    status_code=status.HTTP_201_CREATED,
)
async def render_visual_endpoint(
    visual_id: uuid.UUID,
    payload: RenderRequest = RenderRequest(),
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.create")),
) -> RenderedVisualResponse:
    return await render_service.render_visual(
        session,
        tenant=tenant,
        visual_id=visual_id,
        quality=payload.quality,
    )


@router.get("/{visual_id}/renders", response_model=RenderedVisualList)
async def list_renders(
    visual_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> RenderedVisualList:
    items = await render_service.list_renders(session, tenant=tenant, visual_id=visual_id)
    return RenderedVisualList(items=items)
