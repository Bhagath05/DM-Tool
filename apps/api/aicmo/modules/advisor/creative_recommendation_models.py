"""Creative-recommendation persistence (P0-5C.1 — approved in P0-5B).

A thin **1:1 extension** of :class:`AdvisorRecommendation` that stores ONLY the
creative-specific structured data needed to connect a generation result to its
consultant recommendation. The shared recommendation contract (text, reason,
confidence, evidence/``data_used``, expected_result, impact, asset link, generic
status) stays authoritative in ``advisor_recommendations`` — this table never
duplicates it. Architectural precedent: ``AdvisorOutcome`` (also a 1:1 extension
of ``advisor_recommendations`` via a unique FK).

Asset identity uses the approved typed reference ``result_ref = {kind, id}``
(``result_kind`` + ``result_id``) — mirroring ``GenerationJob.kind`` /
``result_content_id`` and ``creative_asset.source_kind`` / ``source_id``. No new
universal asset table; no per-table recommendation FK; ``result_id`` is
polymorphic so it carries no ORM FK.

Variant identity is ``{result_ref, variant_key}``. The AI-recommended variant
(``recommended_variant_key``) and the USER-selected variant
(``selected_variant_key``) are **separate**: selection is NULL at creation and is
set only by an authenticated user action — an AI recommendation is never silently
treated as a user selection.

Tenant ownership (``organization_id`` + ``brand_id``) is duplicated here solely
for RLS compatibility and MUST be derived authoritatively from the parent
``AdvisorRecommendation`` and the anchoring ``GenerationJob`` at write time (the
builder in P0-5C.2 enforces this consistency; the DB provides FK integrity + the
org-scoped RLS policy). Columns are declared explicitly (not via ``TenantMixin``)
to match the ``QuotaReservation`` precedent and avoid auto-index autogen drift.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base

# Valid typed-asset-reference kinds (result_ref.kind). generated_* produced rows
# + the CS1 canonical creative_asset. Enforced by a CHECK constraint.
CREATIVE_RESULT_KINDS = ("content", "ad", "visual", "campaign", "strategy", "creative_asset")

# Creative-recommendation lifecycle (DISTINCT from AdvisorRecommendation.status,
# which is the generic task status not_started/in_progress/completed/skipped).
CR_DRAFT = "draft"
CR_READY = "ready"
CR_SUPERSEDED = "superseded"
CREATIVE_RECOMMENDATION_STATES = (CR_DRAFT, CR_READY, CR_SUPERSEDED)


class CreativeRecommendation(Base):
    """1:1 creative extension of an :class:`AdvisorRecommendation`."""

    __tablename__ = "creative_recommendation"
    __table_args__ = (
        # 1:1 with the parent recommendation (the extension pattern).
        UniqueConstraint(
            "advisor_recommendation_id", name="uq_creative_recommendation_advisor"
        ),
        CheckConstraint(
            "result_kind IN ('content','ad','visual','campaign','strategy','creative_asset')",
            name="ck_creative_recommendation_result_kind",
        ),
        CheckConstraint(
            "status IN ('draft','ready','superseded')",
            name="ck_creative_recommendation_status",
        ),
        # A selected variant must record who selected it + when (user action).
        CheckConstraint(
            "selected_variant_key IS NULL "
            "OR (selected_by_user_id IS NOT NULL AND selected_at IS NOT NULL)",
            name="ck_creative_recommendation_selection_actor",
        ),
        Index("ix_creative_recommendation_job", "generation_job_id"),
        Index("ix_creative_recommendation_org", "organization_id"),
        Index("ix_creative_recommendation_brand_job", "brand_id", "generation_job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )

    # Tenant ownership — duplicated for RLS; derived authoritatively from the
    # parent recommendation + job (consistency enforced by the P0-5C.2 builder).
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brands.id", ondelete="CASCADE"),
        nullable=False,
    )

    # 1:1 extension FK → the authoritative shared recommendation.
    advisor_recommendation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("advisor_recommendations.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Anchor: the generation job that produced the result this recommendation is about.
    generation_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Typed asset reference (result_ref). result_id is polymorphic → no ORM FK.
    result_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    result_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    # AI-recommended variant (stable key within result_ref). Never a user selection.
    recommended_variant_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # USER-selected variant — NULL at creation; set only by an authenticated user action.
    selected_variant_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    selected_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    selected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Creative lifecycle (distinct from the generic advisor status).
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default=CR_READY)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
