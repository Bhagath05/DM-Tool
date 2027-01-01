"""P0-5C.3 — read-only API schemas for persisted Creative Recommendations.

Serializes the canonical P0-5B contract from the AUTHORITATIVE records only
(``AdvisorRecommendation`` + ``CreativeRecommendation``). Fields with no persisted
source are returned as ``None``/empty and documented as deferred — NEVER
fabricated. A persisted record always means an OK verdict (P0-5C.2 persists
nothing for INSUFFICIENT_EVIDENCE); the absence of a record is reported by the
envelope's ``state``, not by a fabricated INSUFFICIENT_EVIDENCE record.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aicmo.modules.advisor.schemas import DataSourceRef


class ResultRef(BaseModel):
    kind: str
    id: uuid.UUID


class VariantView(BaseModel):
    result_ref: ResultRef
    variant_key: str


class SelectableVariantView(BaseModel):
    """P0-5E.4A — one server-enumerated, selectable creative variant for
    comparison UIs. Derived EXCLUSIVELY from the recommendation's own
    authoritative asset ``output`` (the same allowlist the selection endpoint
    validates against):

      * ``variant_key`` — the exact, stable key ``PUT …/selection`` accepts.
      * ``label`` — deterministic, structural server-side metadata (field +
        1-based index); never fabricated content.
      * ``preview`` — safe user-facing copy for this variant, or ``null`` when
        no safe text can be represented (object variants with no allowlisted
        copy field). Never fabricated; never arbitrary object fields.
    """

    variant_key: str
    label: str
    preview: str | None = None


class CreativeRecommendationView(BaseModel):
    """The canonical creative recommendation, serialized from persisted records."""

    model_config = ConfigDict(from_attributes=True)

    # --- identity (authoritative: creative_recommendation) ---
    id: uuid.UUID
    generation_job_id: uuid.UUID
    result_ref: ResultRef
    advisor_recommendation_id: uuid.UUID

    # --- recommendation (authoritative: advisor_recommendations; OK by construction) ---
    verdict: Literal["OK"] = "OK"
    recommendation: str | None = None  # parent.title
    reason: str | None = None  # parent.why
    # next_action: DEFERRED (not persisted) — omitted rather than fabricated.
    next_action: None = None

    # --- evidence & confidence (authoritative: advisor_recommendations) ---
    confidence: int | None = None
    evidence: list[DataSourceRef] = []
    # DEFERRED (not persisted by P0-5C.2): confidence_reason / evidence_source /
    # assumptions / limitations. Returned null/empty — never fabricated.
    confidence_reason: str | None = None
    evidence_source: str | None = None
    assumptions: list[str] = []
    limitations: list[str] = []

    # --- expected outcome (authoritative: advisor_recommendations) ---
    expected_result: str | None = None
    business_impact_category: str | None = None  # parent.impact_category
    # DEFERRED (not persisted): impact_metric / impact_horizon / impact_basis.
    impact_metric: str | None = None
    impact_horizon: str | None = None
    impact_basis: str | None = None

    # --- variants (authoritative: creative_recommendation; recommended != selected) ---
    recommended_variant: VariantView | None = None
    selected_variant: VariantView | None = None
    alternatives: list[VariantView] = []  # DEFERRED (not persisted) — empty.
    # P0-5E.4A — the FULL server-enumerated selectable set for comparison UIs,
    # derived from the recommendation's own authoritative asset output (exactly
    # the allowlist selection validates against). `recommended_variant` and
    # `selected_variant` are pointers into this set; `alternatives` stays as-is.
    # Empty when the asset has no selectable variants or no output table (e.g.
    # campaigns). Additive — all existing fields unchanged + backward-compatible.
    selectable_variants: list[SelectableVariantView] = []

    # --- approval (no approval persisted yet → advisory; never inferred) ---
    human_approval_required: bool = True
    approval_status: Literal["not_required", "pending", "approved", "rejected"] = "not_required"
    approval_reference: uuid.UUID | None = None  # DEFERRED (P0-5E) — null.

    # --- lifecycle (authoritative: creative_recommendation) ---
    status: str
    version: int
    created_at: datetime
    updated_at: datetime


ReadState = Literal[
    "available",           # job completed + recommendation persisted
    "generation_pending",  # job queued/running — not evaluated yet
    "generation_failed",   # job failed — preserve generation failure semantics
    "not_generated",       # job completed but no recommendation persisted
]


class CreativeRecommendationReadResponse(BaseModel):
    """Envelope distinguishing an available recommendation from the reasons one is
    unavailable — so the frontend can tell pending vs failed vs completed-without
    apart from a completed-with recommendation. 200 for all of these (the job
    exists + the caller is authorized); 404 only when the job is absent/cross-tenant."""

    available: bool
    state: ReadState
    recommendation: CreativeRecommendationView | None = None


class SelectVariantRequest(BaseModel):
    """P0-5E.2 — the minimum selection input. Ownership/actor/timestamp are all
    server-derived; the client supplies ONLY the variant key, validated against
    the server-enumerated variant set of the recommendation's own asset."""

    variant_key: str = Field(min_length=1, max_length=128)
