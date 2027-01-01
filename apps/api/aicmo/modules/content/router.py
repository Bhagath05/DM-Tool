from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.content import service
from aicmo.modules.content.generation_executor import CONTENT_JOB_KIND
from aicmo.modules.content.schemas import (
    GeneratedContentList,
    GeneratedContentResponse,
    GenerateRequest,
    UpdateRequest,
)
from aicmo.modules.generation import service as generation_service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.queue.deps import get_arq_pool
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission

router = APIRouter(prefix="/content", tags=["content"])

_QUEUE_UNAVAILABLE = "Content generation is temporarily unavailable. Please try again shortly."


@router.post(
    "/generate",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_content(
    payload: GenerateRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.create")),
    pool: Any = Depends(get_arq_pool),
) -> GenerationJobResponse:
    """P0-2A — enqueue content generation on the ARQ worker; return a job id.

    The LLM call runs in the worker (never in this request, never a synchronous
    or in-process fallback). The client polls GET /api/v1/jobs/{id} and, once
    completed, fetches the asset via GET /api/v1/content/{result_content_id}.
    """
    # 1. Authorize (require_permission) + validate input + RBAC-scoped ownership
    #    + the usage quota — all BEFORE enqueuing, so a bad/over-quota request
    #    fails fast with its usual 4xx instead of a job that can't succeed.
    await service.validate_generation_request(session, tenant=tenant, payload=payload)

    # 2. If the queue is unavailable, fail EXPLICITLY (503). Never fall back to
    #    synchronous or in-process generation, and never create a job we can't
    #    process.
    if pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    # 3. Idempotency: a client-supplied key dedups accidental double-submits at
    #    the DB (source of truth) — the same active job is reused, so no
    #    duplicate generation or charge.
    idempotency_key = (request.headers.get("X-Idempotency-Key") or "").strip() or None

    # P0-4F.17E.3: atomically reserve quota (fail-closed when
    # billing_enforce_limits is on; identical to create_job when off) + create the
    # job in one transaction, so concurrent submissions cannot over-reserve (F-4).
    from aicmo.modules.billing import reservation as billing_reservation

    job, reused = await billing_reservation.reserve_and_create_job(
        session,
        tenant=tenant,
        kind=CONTENT_JOB_KIND,
        request_payload=payload.model_dump(mode="json"),
        idempotency_key=idempotency_key,
    )
    await session.commit()

    if not reused and not await generation_service.safe_enqueue(
        pool, job_id=job.id, tenant=tenant
    ):
        # Enqueue failed (exception OR None) — compensate + report unavailability.
        # P0-4F.17E.1: safe_enqueue catches transport EXCEPTIONS too (not just a
        # None return), and the queue-recovery sweeper re-dispatches any job left
        # orphaned by a crash or a lost Redis message (F-1).
        await generation_service.mark_enqueue_failed(session, job_id=job.id)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_QUEUE_UNAVAILABLE
        )

    return GenerationJobResponse.model_validate(job)


@router.get("", response_model=GeneratedContentList)
async def list_content(
    saved_only: bool = Query(default=False),
    content_type: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> GeneratedContentList:
    items = await service.list_content(
        session,
        tenant=tenant,
        saved_only=saved_only,
        content_type=content_type,
        limit=limit,
    )
    return GeneratedContentList(items=items)


@router.get("/{content_id}", response_model=GeneratedContentResponse)
async def get_content(
    content_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("library.view")),
) -> GeneratedContentResponse:
    return await service.get_one(session, tenant=tenant, content_id=content_id)


@router.patch("/{content_id}", response_model=GeneratedContentResponse)
async def update_content(
    content_id: uuid.UUID,
    payload: UpdateRequest,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.edit")),
) -> GeneratedContentResponse:
    return await service.set_saved(
        session,
        tenant=tenant,
        content_id=content_id,
        is_saved=payload.is_saved,
    )


@router.delete("/{content_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_content(
    content_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.delete")),
) -> None:
    await service.delete_content(session, tenant=tenant, content_id=content_id)
