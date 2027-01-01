"""Tenant-scoped generation-job status endpoint.

GET /api/v1/jobs/{job_id} — the client polls this after submitting a generation.
On ``completed`` it fetches the produced asset via the asset's own resource
endpoint (e.g. GET /api/v1/content/{result_content_id}).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.db.session import get_db
from aicmo.modules.advisor import (
    creative_recommendation_approval,
    creative_recommendation_read,
    creative_recommendation_select,
)
from aicmo.modules.advisor.creative_recommendation_schemas import (
    CreativeRecommendationReadResponse,
    CreativeRecommendationView,
    SelectVariantRequest,
)
from aicmo.modules.agent_actions import service as approval_service
from aicmo.modules.agent_actions.schemas import ApprovalView
from aicmo.modules.generation import service
from aicmo.modules.generation.schemas import GenerationJobResponse
from aicmo.tenancy.context import TenantContext
from aicmo.tenancy.dependencies import require_permission, require_tenant

router = APIRouter(prefix="/jobs", tags=["generation"])

# P0-4F.17D — read-only operator reconciliation surface. Separate prefix so it is
# never shadowed by GET /jobs/{job_id}. TENANT-SCOPED (the caller's own org/brand
# only) + gated on the elevated, tenant-scoped ``organization.manage`` permission
# (no invented global/superuser role). No mutation is possible through it.
ops_router = APIRouter(prefix="/provider-operations", tags=["generation-ops"])


@ops_router.get("/reconciliation")
async def provider_operations_reconciliation(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    brand_scope: bool = Query(
        default=False, description="Scope the report to the active brand only."
    ),
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("organization.manage")),
) -> dict[str, Any]:
    """Read-only, tenant-scoped provider-operation reconciliation: state counts,
    stale/ambiguous operations, and asset/charge correlation gaps. Exposes no
    prompts, responses, keys or external cost. No state is mutated."""
    from aicmo.modules.generation import provider_ops

    return await provider_ops.reconciliation_report(
        session,
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id if brand_scope else None,
        limit=limit,
        offset=offset,
    )


@router.get("/{job_id}", response_model=GenerationJobResponse)
async def get_generation_job(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_tenant()),
) -> GenerationJobResponse:
    # get_job enforces brand ownership (404 for another tenant's job).
    job = await service.get_job(session, tenant=tenant, job_id=job_id)
    resp = GenerationJobResponse.model_validate(job)
    # P0-5C.3 — optional embedded convenience snapshot (nullable; dedicated
    # endpoint remains authoritative). A single bounded tenant-scoped read that
    # never triggers a build; None whenever no recommendation is available.
    resp.recommendation = await creative_recommendation_read.snapshot_for_job(
        session, tenant=tenant, job=job
    )
    return resp


@router.get("/{job_id}/recommendation", response_model=CreativeRecommendationReadResponse)
async def get_generation_recommendation(
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_tenant()),
) -> CreativeRecommendationReadResponse:
    """Authoritative, READ-ONLY recommendation retrieval for a generation job.

    404 for an absent or cross-tenant job (reuses the existing get_job IDOR
    behavior); otherwise 200 with an availability-aware envelope distinguishing
    pending / failed / completed-without / completed-with. Never invokes the
    builder, an LLM, a paid provider, quota/metering, or any mutation."""
    job = await service.get_job(session, tenant=tenant, job_id=job_id)
    return await creative_recommendation_read.read_for_job(session, tenant=tenant, job=job)


@router.put("/{job_id}/recommendation/selection", response_model=CreativeRecommendationView)
async def select_generation_variant(
    job_id: uuid.UUID,
    payload: SelectVariantRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.edit")),
) -> CreativeRecommendationView:
    """P0-5E.2 — select a generated creative variant for this job's recommendation.

    Authorized (`content.edit`) + tenant-scoped (get_job 404s cross-tenant). The
    submitted `variant_key` is validated against the server-enumerated variant set
    of the recommendation's OWN asset; actor + timestamp are server-derived. The
    AI-recommended variant is never overwritten. No approval/execution/publish."""
    job = await service.get_job(session, tenant=tenant, job_id=job_id)
    view = await creative_recommendation_select.select_variant(
        session,
        tenant=tenant,
        job=job,
        variant_key=payload.variant_key,
        request_id=getattr(request.state, "request_id", None),
    )
    await session.commit()
    return view


@router.post(
    "/{job_id}/recommendation/approval-request", response_model=ApprovalView, status_code=201
)
async def request_variant_approval(
    job_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_db),
    tenant: TenantContext = Depends(require_permission("content.create")),
) -> ApprovalView:
    """P0-5E.3 — request human approval for the variant CURRENTLY selected on this
    job's recommendation. The client supplies nothing but the job id: the variant,
    recommendation, result ref and actor are all read server-side and bound into
    the exact-action fingerprint (reusing agent_action_approvals). Authorization
    only — nothing is published or executed. Approve/reject/read reuse the generic
    /api/v1/agent/actions endpoints."""
    job = await service.get_job(session, tenant=tenant, job_id=job_id)
    row = await creative_recommendation_approval.request_variant_approval(
        session, tenant=tenant, job=job, request_id=getattr(request.state, "request_id", None)
    )
    await session.commit()
    return approval_service._view(row)
