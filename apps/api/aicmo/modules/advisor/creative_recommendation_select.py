"""P0-5E.2 — variant selection write path (read-safe, tenant-isolated).

An authorized user selects a generated creative variant for a persisted
``CreativeRecommendation``. The selected key is validated against the variant set
the SERVER enumerates from the recommendation's OWN authoritative asset output —
never a client-supplied key, id, or path. Selection writes
``selected_variant_key`` + the authenticated actor + a server UTC timestamp, and
NEVER touches the AI ``recommended_variant_key``.

Variant enumeration is an explicit allowlist of known variant-bearing fields in
the generator ``output`` JSONB — NOT arbitrary JSON traversal / JSONPath. Keys:

  * ``output.<field>.<index>`` for each allowlisted list field present (any
    element type — the key identifies a stable position)
  * ``output.primary`` when a scalar ``primary`` string is present

This milestone implements selection only — NO approval, execution, or publishing.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.modules.advisor.creative_recommendation_models import CR_READY, CreativeRecommendation
from aicmo.modules.advisor.creative_recommendation_read import _build_view, _load_output
from aicmo.modules.advisor.creative_recommendation_schemas import CreativeRecommendationView
from aicmo.modules.advisor.creative_variant_enum import enumerate_variant_keys
from aicmo.modules.advisor.models import AdvisorRecommendation
from aicmo.modules.audit import service as audit_service
from aicmo.modules.generation.models import STATUS_COMPLETED, GenerationJob
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

# Variant enumeration + the authoritative asset-output loader are the shared,
# single-source-of-truth helpers: enumeration in ``creative_variant_enum`` (pure)
# and ``_load_output`` in ``creative_recommendation_read`` (the read layer). Both
# are re-exported from this module's namespace so existing importers
# (P0-5E.3 ``creative_recommendation_approval``) continue to resolve unchanged.
__all__ = ["SelectionError", "_load_output", "enumerate_variant_keys", "select_variant"]


class SelectionError(HTTPException):
    pass


async def select_variant(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    job: GenerationJob,
    variant_key: str,
    request_id: str | None = None,
) -> CreativeRecommendationView:
    """Validate + persist a variant selection for the job's recommendation.

    `job` is already tenant-verified by the caller (get_job → 404 cross-tenant).
    Everything else (org/brand/asset/actor) is server-derived. Row-locks the
    recommendation so concurrent selects can't interleave; idempotent on an
    identical key (no timestamp churn, no duplicate audit)."""
    if job.status != STATUS_COMPLETED:
        raise SelectionError(status.HTTP_409_CONFLICT, "Generation is not complete.")

    # Lock the recommendation row for this job (tenant-scoped, latest ready).
    cr = await session.scalar(
        select(CreativeRecommendation)
        .where(
            CreativeRecommendation.generation_job_id == job.id,
            CreativeRecommendation.organization_id == tenant.organization_id,
            CreativeRecommendation.brand_id == tenant.brand_id,
            CreativeRecommendation.status == CR_READY,
        )
        .order_by(CreativeRecommendation.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if cr is None:
        raise SelectionError(status.HTTP_404_NOT_FOUND, "No recommendation to select a variant for.")

    # Parent (tenant-scoped) — needed for the view + ownership cross-check.
    parent = await session.scalar(
        select(AdvisorRecommendation).where(
            AdvisorRecommendation.id == cr.advisor_recommendation_id,
            AdvisorRecommendation.organization_id == tenant.organization_id,
            AdvisorRecommendation.brand_id == tenant.brand_id,
        )
    )
    if parent is None:
        raise SelectionError(status.HTTP_404_NOT_FOUND, "Recommendation not found.")

    # Enumerate valid keys from the recommendation's OWN authoritative asset.
    output = await _load_output(
        session, result_kind=cr.result_kind, result_id=cr.result_id, brand_id=cr.brand_id
    )
    valid = enumerate_variant_keys(output)
    if not valid:
        raise SelectionError(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "This creative has no selectable variants.",
        )
    if variant_key not in valid:
        # Never echo the valid set or asset contents; just reject.
        raise SelectionError(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid variant for this creative.")

    # Idempotent: an identical re-selection changes nothing (no churn / no audit).
    if cr.selected_variant_key == variant_key:
        return _build_view(cr, parent, output=output)

    previous = cr.selected_variant_key
    cr.selected_variant_key = variant_key
    cr.selected_by_user_id = tenant.user_uuid
    cr.selected_at = datetime.now(UTC)
    await session.flush()
    # Reload server-computed columns (updated_at onupdate) within the async
    # context so building the view never triggers a sync lazy-load.
    await session.refresh(cr)

    await audit_service.record(
        session,
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id,
        actor_user_id=tenant.user_uuid,
        action="creative_recommendation.variant_selected",
        target_type="creative_recommendation",
        target_id=cr.id,
        before={"selected_variant_key": previous},
        after={"selected_variant_key": variant_key},
        metadata={
            "generation_job_id": str(cr.generation_job_id),
            "result_kind": cr.result_kind,
            "result_id": str(cr.result_id),
            "request_id": request_id,
        },
    )
    log.info(
        "creative_recommendation.variant_selected",
        creative_recommendation_id=str(cr.id),
        generation_job_id=str(cr.generation_job_id),
    )
    return _build_view(cr, parent, output=output)
