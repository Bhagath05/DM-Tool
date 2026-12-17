"""P0-5C.3 — read-only Creative Recommendation retrieval.

Serializes the persisted recommendation for a (tenant-verified) generation job.
Pure SELECTs, tenant-scoped at the DB-query level across the job, the extension,
and the parent recommendation. NEVER invokes the builder, an LLM, a provider,
quota/metering, or any mutation — reading is side-effect-free.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.modules.advisor.creative_recommendation_models import CR_READY, CreativeRecommendation
from aicmo.modules.advisor.creative_recommendation_schemas import (
    CreativeRecommendationReadResponse,
    CreativeRecommendationView,
    ResultRef,
    VariantView,
)
from aicmo.modules.advisor.creative_variant_enum import enumerate_selectable_variants
from aicmo.modules.advisor.models import AdvisorRecommendation
from aicmo.modules.advisor.schemas import DataSourceRef
from aicmo.modules.generation.models import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    GenerationJob,
)
from aicmo.tenancy.context import TenantContext


def _evidence(parent: AdvisorRecommendation) -> list[DataSourceRef]:
    out: list[DataSourceRef] = []
    for d in parent.data_used or []:
        if isinstance(d, dict):
            try:
                out.append(DataSourceRef.model_validate(d))
            except Exception:  # never let a malformed row break a read
                continue
    return out


def _variant(result_ref: ResultRef, key: str | None) -> VariantView | None:
    return VariantView(result_ref=result_ref, variant_key=key) if key else None


# The produced tables that carry an `output` JSONB (verified). campaign_plans has
# no `output` → no selectable variants (documented limitation). `table` is only
# ever read from this fixed allowlist — never from caller input.
# Per-kind output loads as fully static SQL statements (table name is a
# compile-time literal, values are bound parameters — no runtime SQL string
# construction). Keyed by the fixed set of kinds that persist an output table.
_OUTPUT_SQL = {
    "content": text("SELECT output FROM generated_content WHERE id = :rid AND brand_id = :bid"),
    "ad": text("SELECT output FROM generated_ads WHERE id = :rid AND brand_id = :bid"),
    "visual": text("SELECT output FROM generated_visuals WHERE id = :rid AND brand_id = :bid"),
}


async def _load_output(
    session: AsyncSession, *, result_kind: str, result_id: uuid.UUID, brand_id: uuid.UUID
) -> dict | None:
    """Load the authoritative asset `output` JSONB, tenant-scoped by brand. None
    when the kind has no output table (e.g. campaigns) or the row is absent.
    Pure SELECT — no builder, no provider, no mutation."""
    stmt = _OUTPUT_SQL.get(result_kind)
    if stmt is None:
        return None
    row = (
        await session.execute(stmt, {"rid": str(result_id), "bid": str(brand_id)})
    ).first()
    if row is None:
        return None
    out = row[0]
    return out if isinstance(out, dict) else {}


def _build_view(
    cr: CreativeRecommendation,
    parent: AdvisorRecommendation,
    *,
    output: object | None = None,
) -> CreativeRecommendationView:
    """Serialize the persisted recommendation. When the asset `output` is passed
    (a prior tenant-scoped SELECT), the full P0-5E.4A ``selectable_variants`` set
    is derived from it; absent it (None), the set is empty — never fabricated."""
    result_ref = ResultRef(kind=cr.result_kind, id=cr.result_id)
    return CreativeRecommendationView(
        id=cr.id,
        generation_job_id=cr.generation_job_id,
        result_ref=result_ref,
        advisor_recommendation_id=cr.advisor_recommendation_id,
        verdict="OK",  # a persisted record is an OK verdict by construction
        recommendation=parent.title,
        reason=parent.why,
        confidence=parent.confidence,
        evidence=_evidence(parent),
        expected_result=parent.expected_result,
        business_impact_category=parent.impact_category,
        recommended_variant=_variant(result_ref, cr.recommended_variant_key),
        selected_variant=_variant(result_ref, cr.selected_variant_key),
        selectable_variants=enumerate_selectable_variants(output),
        status=cr.status,
        version=cr.schema_version,
        created_at=cr.created_at,
        updated_at=cr.updated_at,
    )


async def _load_view(
    session: AsyncSession, *, tenant: TenantContext, job: GenerationJob
) -> CreativeRecommendationView | None:
    """Load the persisted recommendation view for a COMPLETED job, or None. Tenant
    isolation is enforced in SQL across BOTH the extension and the parent."""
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
    )
    if cr is None:
        return None
    parent = await session.scalar(
        select(AdvisorRecommendation).where(
            AdvisorRecommendation.id == cr.advisor_recommendation_id,
            AdvisorRecommendation.organization_id == tenant.organization_id,
            AdvisorRecommendation.brand_id == tenant.brand_id,
        )
    )
    if parent is None:
        # Missing / cross-tenant / inconsistent parent → fail safe (never expose partial data).
        return None
    # One bounded, tenant-scoped (brand) SELECT of the recommendation's OWN asset
    # output, so the selectable-variant set is authoritative and consistent across
    # the dedicated GET and the embedded snapshot. Pure read — no N+1, no builder,
    # no provider. None (no output table / absent row) → empty selectable set.
    output = await _load_output(
        session, result_kind=cr.result_kind, result_id=cr.result_id, brand_id=cr.brand_id
    )
    return _build_view(cr, parent, output=output)


async def read_for_job(
    session: AsyncSession, *, tenant: TenantContext, job: GenerationJob
) -> CreativeRecommendationReadResponse:
    """Availability-aware read for a tenant-verified job. 200 for every state
    here; the caller returns 404 only for an absent/cross-tenant job (via get_job)."""
    if job.status in (STATUS_QUEUED, STATUS_RUNNING):
        return CreativeRecommendationReadResponse(available=False, state="generation_pending")
    if job.status == STATUS_FAILED:
        return CreativeRecommendationReadResponse(available=False, state="generation_failed")
    if job.status == STATUS_COMPLETED:
        view = await _load_view(session, tenant=tenant, job=job)
        if view is None:
            return CreativeRecommendationReadResponse(available=False, state="not_generated")
        return CreativeRecommendationReadResponse(available=True, state="available", recommendation=view)
    # Defensive: any unknown status is treated as not-yet-available.
    return CreativeRecommendationReadResponse(available=False, state="not_generated")


async def snapshot_for_job(
    session: AsyncSession, *, tenant: TenantContext, job: GenerationJob
) -> CreativeRecommendationView | None:
    """The optional embedded convenience snapshot for the job response. A single
    bounded, tenant-scoped read (no N+1; the job response serves one job). Returns
    None whenever a recommendation is not available — never triggers a build."""
    if job.status != STATUS_COMPLETED:
        return None
    return await _load_view(session, tenant=tenant, job=job)
