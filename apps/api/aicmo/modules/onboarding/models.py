from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint, desc
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TenantMixin, TimestampMixin

AnalysisStatus = Literal["pending", "completed", "failed"]


class BusinessProfile(Base, TimestampMixin, TenantMixin):
    """One row per Clerk user. The source-of-truth for every downstream
    module (trends, content, ads, analytics)."""

    __tablename__ = "business_profiles"
    # P0-4B — declare existing DB objects (composite index + split user_id's
    # unique index into a non-unique Index + a named UniqueConstraint); drop
    # the redundant single-col brand_id index (composite leads with brand_id).
    __table_args__ = (
        Index("ix_business_profiles_brand_id_created_at", "brand_id", desc("created_at")),
        Index("ix_business_profiles_user_id", "user_id"),
        UniqueConstraint("user_id", name="uq_business_profiles_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(255))

    business_name: Mapped[str] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(512), nullable=True)
    industry: Mapped[str] = mapped_column(String(128))
    business_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_audience: Mapped[str] = mapped_column(Text)
    brand_tone: Mapped[str] = mapped_column(String(64))

    # JSONB string-arrays. Cheaper than separate tables for short lists and
    # the rows here are rarely queried by element.
    competitors: Mapped[list[str]] = mapped_column(JSONB, default=list)
    goals: Mapped[list[str]] = mapped_column(JSONB, default=list)
    preferred_platforms: Mapped[list[str]] = mapped_column(JSONB, default=list)

    # ---- Phase 2.0 conversational-onboarding fields ----
    # All four are nullable for backward compatibility with profiles created
    # via the legacy wizard. The new stepper collects them; downstream
    # modules ignore them today and read them as needed in Phase 2.1+.
    business_location: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    current_monthly_leads_band: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    monthly_budget_band: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    primary_goal_text: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )

    # ---- Phase 3.1 AI business-understanding fields ----
    # Structured business context the autonomous system reasons over. All
    # optional + backward-compatible (existing rows default to empty/NULL).
    # Populated by the profile form or inferred by the AI analysis.
    products: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    services: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    unique_selling_points: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    pricing: Mapped[str | None] = mapped_column(Text, nullable=True)
    # idea | launching | growing | established | scaling
    growth_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # ---- Phase 8 Brand Brain — structured brand identity ----
    # The visual + verbal signature every AI generator inherits via the
    # generation-context block. All backward-compatible (empty / NULL).
    brand_colors: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    fonts: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    keywords: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    brand_rules: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    writing_style: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ---- Persona segmentation ----
    # NOT an authorization role (those live in member_roles). A free hint
    # about WHO the user is so downstream copy + tutorials can adapt:
    # solo_founder, in_house_marketer, agency, freelancer, consultant, other.
    # CHECK constraint on the DB side enforces the enum (migration 0019).
    persona: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # AI-generated insights. Populated asynchronously after onboarding.
    analysis_status: Mapped[str] = mapped_column(String(16), default="pending")
    analysis: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    analysis_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ---- Phase 7.20 Stage 2b — Business Economics (structured inputs) ----
    # Brand-scoped, provenance-tagged financial inputs (price, costs, LTV inputs,
    # budget, targets, currency, period). DISTINCT from `analysis`: it is never
    # written by the onboarding AI analyzer, so re-analysis cannot erase it.
    # Validated on write by business_dna.economics_schema.BusinessEconomics.
    economics: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
