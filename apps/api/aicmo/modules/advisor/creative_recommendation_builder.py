"""P0-5C.2 — CreativeRecommendationBuilder.

For a COMPLETED generation job, build a consultant recommendation for the produced
creative by REUSING the advisor grounding stack — never a parallel system:

  * ``gather_intelligence_signals`` → business context + evidence (DataSourceRef[])
  * ``has_minimum_evidence`` → the OK vs INSUFFICIENT_EVIDENCE gate
  * ``_confidence_cap`` → evidence-capped confidence (no LLM self-assessment)

It is **LLM-free** (no external provider call — honours the Stage-H "no new paid
calls" rule and the ``evaluate_creative`` precedent), **best-effort** (callers run
it in a separate, swallowed transaction so a failure never touches the generation)
and **idempotent** (a deterministic id + ``ON CONFLICT DO NOTHING`` make retries /
concurrent runs safe and never overwrite a user's selection or approval).

On OK it persists the shared contract in ``advisor_recommendations`` + the
creative-specific ``creative_recommendation`` extension (atomic). On
INSUFFICIENT_EVIDENCE it persists **nothing** — the asset stays, the limitation is
reported, and no confidence/outcome is fabricated.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

import structlog
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.modules.advisor.creative_recommendation_models import (
    CR_READY,
    CreativeRecommendation,
)
from aicmo.modules.advisor.dedupe import recommendation_id_from_fingerprint
from aicmo.modules.advisor.intelligence import _clamp_confidence, _confidence_cap
from aicmo.modules.advisor.models import AdvisorRecommendation
from aicmo.modules.advisor.signals import gather_intelligence_signals, has_minimum_evidence
from aicmo.modules.generation.models import STATUS_COMPLETED, GenerationJob
from aicmo.modules.onboarding import service as onboarding_service
from aicmo.modules.onboarding.schemas import BusinessProfileResponse
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

SCHEMA_VERSION = 1

# job.kind -> result_ref.kind (both already aligned). Mapped the 4 brand-scoped
# produced tables for the defense-in-depth ownership row-check; 'strategy' relies
# on the job's own (tenant-verified) authority.
_RESULT_KIND_BY_JOB_KIND = {
    "content": "content",
    "ad": "ad",
    "visual": "visual",
    "campaign": "campaign",
    "strategy": "strategy",
}
# Per-kind ownership probes as fully static SQL statements (no runtime string
# interpolation into SQL — the table name is a compile-time literal, values are
# bound parameters). Keyed by the fixed set of brand-scoped produced kinds.
_OWNERSHIP_SQL = {
    "content": text("SELECT 1 FROM generated_content WHERE id = :rid AND brand_id = :bid"),
    "ad": text("SELECT 1 FROM generated_ads WHERE id = :rid AND brand_id = :bid"),
    "visual": text("SELECT 1 FROM generated_visuals WHERE id = :rid AND brand_id = :bid"),
    "campaign": text("SELECT 1 FROM campaign_plans WHERE id = :rid AND brand_id = :bid"),
}

# Failure / outcome categories (structured; no sensitive data).
CAT_OK = "ok"
CAT_INSUFFICIENT_EVIDENCE = "insufficient_evidence"
CAT_INVALID_OWNERSHIP = "invalid_ownership"
CAT_MISSING_RESULT = "missing_generation_result"
CAT_PERSISTENCE = "persistence_failure"
CAT_IDEMPOTENT_NOOP = "idempotent_noop"


@dataclass
class CreativeRecommendationResult:
    verdict: str  # "OK" | "INSUFFICIENT_EVIDENCE"
    category: str
    created: bool = False
    advisor_recommendation_id: uuid.UUID | None = None
    creative_recommendation_id: uuid.UUID | None = None
    confidence: int | None = None
    recommended_variant_key: str | None = None
    limitations: list[str] = field(default_factory=list)


def _fingerprint(job_id: uuid.UUID, result_kind: str, result_id: uuid.UUID) -> str:
    return f"creative:{job_id}:{result_kind}:{result_id}:v{SCHEMA_VERSION}"


async def _result_owned_by_brand(
    session: AsyncSession, *, kind: str, result_id: uuid.UUID, brand_id: uuid.UUID
) -> bool:
    """Defense-in-depth: confirm the produced row belongs to the tenant brand.
    Only the four brand-scoped produced tables are row-checked; other kinds rely
    on the (already tenant-verified) GenerationJob authority."""
    stmt = _OWNERSHIP_SQL.get(kind)
    if stmt is None:
        return True
    row = await session.execute(stmt, {"rid": str(result_id), "bid": str(brand_id)})
    return row.first() is not None


def _recommended_variant_key(job: GenerationJob) -> str | None:
    """Best-effort stable key for the AI-recommended variant. The generators emit
    a ``primary`` + ``variants``/``cta_variants`` list inside the result; the
    primary is the recommended default. Returns a deterministic path or None — it
    never invents a key, and never sets a USER selection."""
    payload = job.request_payload if isinstance(job.request_payload, dict) else {}
    # Conservative: only claim a variant key when the request shape makes the
    # 'primary' the stable default. Otherwise leave it unset (P0-5C.3/5D may
    # resolve richer per-asset variant keys from the stored output).
    if payload:
        return "output.primary"
    return None


def _grounded_reason(job: GenerationJob, signals) -> str:
    """A grounded, non-fabricated one-liner (<=140 chars) citing real signals —
    no invented numbers."""
    bits = []
    if signals.has_outcomes:
        bits.append("recent outcome history")
    if signals.has_connectors:
        bits.append("connected channel data")
    if signals.has_content_intel:
        bits.append("your content performance")
    basis = ", ".join(bits) or "your business brain"
    return f"Grounded in {basis}; review the recommended variant before publishing."[:140]


async def build_for_job(
    session: AsyncSession, *, tenant: TenantContext, job_id: uuid.UUID
) -> CreativeRecommendationResult:
    """Build + persist (OK) or report (INSUFFICIENT_EVIDENCE) a creative
    recommendation for a completed job. Caller owns isolation — see
    ``try_build_for_job``. Commits on success."""
    # 1-2. Load the job and verify ownership (authoritative — never trust caller IDs).
    job = await session.get(GenerationJob, job_id)
    if job is None:
        return CreativeRecommendationResult("INSUFFICIENT_EVIDENCE", CAT_MISSING_RESULT)
    if job.organization_id != tenant.organization_id or job.brand_id != tenant.brand_id:
        log.warning("creative_rec.ownership_mismatch", job_id=str(job_id))
        return CreativeRecommendationResult("INSUFFICIENT_EVIDENCE", CAT_INVALID_OWNERSHIP)

    # 3-4. Completion + result resolution + result ownership.
    if job.status != STATUS_COMPLETED or job.result_content_id is None:
        return CreativeRecommendationResult("INSUFFICIENT_EVIDENCE", CAT_MISSING_RESULT)
    result_kind = _RESULT_KIND_BY_JOB_KIND.get(job.kind, job.kind)
    result_id = job.result_content_id
    if not await _result_owned_by_brand(
        session, kind=result_kind, result_id=result_id, brand_id=job.brand_id
    ):
        log.warning("creative_rec.result_ownership_mismatch", job_id=str(job_id))
        return CreativeRecommendationResult("INSUFFICIENT_EVIDENCE", CAT_INVALID_OWNERSHIP)

    # Idempotency: deterministic parent id from the job/result/schema identity.
    fp = _fingerprint(job_id, result_kind, result_id)
    advisor_rec_id = recommendation_id_from_fingerprint(fp)
    existing = await session.scalar(
        select(CreativeRecommendation).where(
            CreativeRecommendation.advisor_recommendation_id == advisor_rec_id
        )
    )
    if existing is not None:
        # Already built — never overwrite (preserves selection + approval state).
        return CreativeRecommendationResult(
            "OK", CAT_IDEMPOTENT_NOOP,
            created=False,
            advisor_recommendation_id=advisor_rec_id,
            creative_recommendation_id=existing.id,
            confidence=None,
            recommended_variant_key=existing.recommended_variant_key,
        )

    # 5. Business context (profile). No profile → cannot ground → INSUFFICIENT_EVIDENCE.
    profile_row = await onboarding_service.get_profile_or_none(session, job.brand_id)
    if profile_row is None:
        return CreativeRecommendationResult(
            "INSUFFICIENT_EVIDENCE", CAT_INSUFFICIENT_EVIDENCE,
            limitations=["Complete business onboarding to ground creative recommendations."],
        )
    profile = BusinessProfileResponse.model_validate(profile_row)

    # 6-7. Evidence + sufficiency gate (reused).
    signals = await gather_intelligence_signals(session, profile=profile, tenant=tenant)
    if not has_minimum_evidence(signals):
        return CreativeRecommendationResult(
            "INSUFFICIENT_EVIDENCE", CAT_INSUFFICIENT_EVIDENCE,
            limitations=list(signals.setup_steps)
            or ["Not enough measurable activity to ground a recommendation yet."],
        )

    # 8-9. Evidence-capped confidence (LLM-free → confidence == the evidence cap).
    cap = _confidence_cap(
        has_outcomes=signals.has_outcomes,
        has_connectors=signals.has_connectors,
        has_content_intel=signals.has_content_intel,
        has_lead_intel=signals.has_lead_intel,
        activity_signals=signals.activity_signals,
    )
    confidence = _clamp_confidence(cap, cap)
    data_used = [ds.model_dump() for ds in signals.data_sources]
    reason = _grounded_reason(job, signals)
    recommended_key = _recommended_variant_key(job)

    # 10-11. Persist parent + extension atomically, idempotently (DB-enforced).
    now_cols = {"fp": fp, "aid": str(advisor_rec_id)}
    try:
        async with session.begin_nested():
            await session.execute(
                pg_insert(AdvisorRecommendation)
                .values(
                    id=advisor_rec_id,
                    organization_id=tenant.organization_id,
                    brand_id=tenant.brand_id,
                    user_id=tenant.user_id,
                    record_type="recommendation_created",
                    title=f"Recommendation for your generated {result_kind}",
                    description="",
                    status="not_started",
                    impact_score=0,
                    confidence=confidence,
                    why=reason,
                    data_used=data_used,
                    # Expected outcome: qualitative only — no fabricated numbers
                    # (impact basis is an assumption until performance history exists).
                    expected_result="May improve engagement for this objective; "
                    "exact impact depends on reach and audience fit.",
                    source_surface="creative_generation",
                    source_fingerprint=fp,
                    generator_hint={
                        "result_kind": result_kind,
                        "result_id": str(result_id),
                        "generation_job_id": str(job_id),
                    },
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            cr_id = uuid.uuid4()
            await session.execute(
                pg_insert(CreativeRecommendation)
                .values(
                    id=cr_id,
                    organization_id=tenant.organization_id,
                    brand_id=tenant.brand_id,
                    advisor_recommendation_id=advisor_rec_id,
                    generation_job_id=job_id,
                    result_kind=result_kind,
                    result_id=result_id,
                    recommended_variant_key=recommended_key,
                    # selected_* intentionally left NULL — only a user sets a selection.
                    status=CR_READY,
                    schema_version=SCHEMA_VERSION,
                )
                .on_conflict_do_nothing(constraint="uq_creative_recommendation_advisor")
            )
        await session.commit()
    except Exception:
        await session.rollback()
        log.warning("creative_rec.persistence_failed", job_id=str(job_id), **now_cols)
        return CreativeRecommendationResult(
            "INSUFFICIENT_EVIDENCE", CAT_PERSISTENCE, limitations=["Could not persist the recommendation."]
        )

    # Resolve the final persisted extension (handles a concurrent winner).
    row = await session.scalar(
        select(CreativeRecommendation).where(
            CreativeRecommendation.advisor_recommendation_id == advisor_rec_id
        )
    )
    return CreativeRecommendationResult(
        "OK", CAT_OK,
        created=row is not None,
        advisor_recommendation_id=advisor_rec_id,
        creative_recommendation_id=row.id if row else None,
        confidence=confidence,
        recommended_variant_key=recommended_key,
    )


async def try_build_for_job(tenant: TenantContext, job_id: uuid.UUID) -> None:
    """Best-effort, fully isolated follow-up: opens its OWN session + authorized
    org RLS context, swallows every error, and NEVER affects the generation. Safe
    to call after a job's asset transaction has already committed."""
    from aicmo.db import rls as _rls
    from aicmo.db.session import SessionLocal

    try:
        async with SessionLocal() as s:
            await _rls.set_request_context(
                s, organization_id=tenant.organization_id, user_uuid=tenant.user_uuid
            )
            res = await build_for_job(s, tenant=tenant, job_id=job_id)
            log.info(
                "creative_rec.built",
                job_id=str(job_id),
                verdict=res.verdict,
                category=res.category,
                created=res.created,
            )
    except Exception as e:  # best-effort — a recommendation failure never fails the job
        log.warning(
            "creative_rec.build_skipped", job_id=str(job_id), error_type=type(e).__name__
        )
