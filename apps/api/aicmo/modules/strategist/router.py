"""Marketing Strategist HTTP surface.

  POST /strategist/generate  — enqueue strategy generation on the ARQ worker;
                               returns 202 + a job (content.create). The single
                               LLM call runs in the worker, which fills in a
                               pre-created pending strategy record; the client
                               polls GET /strategist/latest (record) or
                               GET /api/v1/jobs/{id} (job).
  GET  /strategist/latest    — the current strategy. analytics.view.
  GET  /strategist           — strategy history. analytics.view.

All tenant-scoped via require_permission; every query filters by brand_id.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.generation import service as generation_service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.modules.strategist import service
from aicmo.modules.strategist.schemas import (
    MarketingStrategyList,
    MarketingStrategyResponse,
)
from aicmo.queue.deps import get_arq_pool
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission

router = APIRouter(prefix="/strategist", tags=["strategist"])

_QUEUE_UNAVAILABLE = "Strategy generation is temporarily unavailable. Please try again shortly."


@router.post(
    "/generate",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate(
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.create")),
    pool: Any = Depends(get_arq_pool),
) -> GenerationJobResponse:
    """P0-2E — enqueue strategy generation on the ARQ worker (no FastAPI
    BackgroundTasks). Validates the profile BEFORE enqueuing; a pending record +
    queued job are created atomically; at most one strategy job is active per
    brand (same key reuses, a different key while active → 409)."""
    # Authorize + validate (profile 409) BEFORE enqueuing. No quota/metering
    # (strategist is intentionally no-billing — preserved).
    await service.validate_generation_request(session, tenant=tenant)

    if pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    idempotency_key = (request.headers.get("X-Idempotency-Key") or "").strip() or None
    try:
        job, record, reused = await service.submit_strategy_job(
            session, tenant=tenant, idempotency_key=idempotency_key
        )
    except service.StrategyJobConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A strategy generation is already in progress for this brand.",
        ) from exc

    if not reused and not await generation_service.safe_enqueue(
        pool, job_id=job.id, tenant=tenant
    ):
        # P0-4F.17E.1: safe_enqueue catches transport exceptions (not just None).
        # Compensate the job + its pending record here; the queue-recovery sweeper
        # also re-dispatches any strategy job orphaned by a crash or a lost Redis
        # message (and its record is reconciled when the job reaches a terminal
        # state) — so neither is left orphaned (F-1).
        await generation_service.mark_enqueue_failed(session, job_id=job.id)
        record.status = "failed"
        record.error = "Could not enqueue the strategy job — the queue was unavailable."
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    return GenerationJobResponse.model_validate(job)


@router.get("/latest", response_model=MarketingStrategyResponse)
async def get_latest(
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("analytics.view")),
) -> MarketingStrategyResponse:
    row = await service.latest(session, brand_id=tenant.brand_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No marketing strategy yet — generate one.",
        )
    return MarketingStrategyResponse.model_validate(row)


@router.get("", response_model=MarketingStrategyList)
async def list_history(
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("analytics.view")),
) -> MarketingStrategyList:
    return await service.list_strategies(session, brand_id=tenant.brand_id)
