"""Tenant-scoped generation-job status endpoint.

GET /api/v1/jobs/{job_id} — the client polls this after submitting a generation.
On ``completed`` it fetches the produced asset via the asset's own resource
endpoint (e.g. GET /api/v1/content/{result_content_id}).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.generation import service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_tenant

router = APIRouter(prefix="/jobs", tags=["generation"])


@router.get("/{job_id}", response_model=GenerationJobResponse)
async def get_generation_job(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_tenant()),
) -> GenerationJobResponse:
    # get_job enforces brand ownership (404 for another tenant's job).
    job = await service.get_job(session, tenant=tenant, job_id=job_id)
    return GenerationJobResponse.model_validate(job)
