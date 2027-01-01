from __future__ import annotations

import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, desc, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TenantMixin, TimestampMixin


class CampaignPlan(Base, TimestampMixin, TenantMixin):
    """One row per generated campaign plan.

    `strategy` holds the envelope (theme + funnel + platforms + visual
    direction + sequence). `calendar` holds the per-day publish slots.
    Splitting them lets future analytics group across plans on either
    dimension without parsing the other blob.
    """

    __tablename__ = "campaign_plans"
    # P0-4B — declare existing DB composite/partial indexes; drop redundant
    # single-col brand_id index (composites lead with brand_id).
    __table_args__ = (
        Index("ix_campaign_plans_brand_created", "brand_id", desc("created_at")),
        Index("ix_campaign_plans_brand_id_created_at", "brand_id", desc("created_at")),
        Index(
            "ix_campaign_plans_brand_saved",
            "brand_id",
            desc("created_at"),
            postgresql_where=text("is_saved"),
        ),
        Index("ix_campaign_plans_brand_type", "brand_id", "campaign_type"),
        Index("ix_campaign_plans_objective_id", "objective_id"),
        Index("ix_campaign_plans_trend_report_id", "trend_report_id"),
        Index("ix_campaign_plans_user_created", "user_id", desc("created_at")),
    )

    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE"), nullable=False
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[str] = mapped_column(String(255), index=True)

    business_profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("business_profiles.id", ondelete="CASCADE"),
        index=True,
    )
    trend_report_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("trend_reports.id", ondelete="SET NULL"),
        nullable=True,
    )
    landing_page_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("landing_pages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # P0-4B — pre-existing DB column + FK (links a plan to a Growth Objective,
    # the Creative Studio outcome layer). Declared here so ORM metadata matches
    # the DB; nullable, no data change.
    objective_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "growth_objective.id",
            name="campaign_plans_objective_id_fkey",
            ondelete="SET NULL",
        ),
        nullable=True,
    )

    campaign_type: Mapped[str] = mapped_column(String(32))
    duration_days: Mapped[int] = mapped_column(Integer)
    goal: Mapped[str] = mapped_column(String(255))
    tone: Mapped[str] = mapped_column(String(64))

    strategy: Mapped[dict] = mapped_column(JSONB)
    calendar: Mapped[dict] = mapped_column(JSONB)

    is_saved: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
