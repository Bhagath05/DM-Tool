"""ORM models for the Advisor memory layer."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TenantMixin, TimestampMixin


class AdvisorRecommendation(Base, TimestampMixin, TenantMixin):
    __tablename__ = "advisor_recommendations"
    # P0-4B — declare existing DB composite indexes (no schema change).
    __table_args__ = (
        Index("ix_advisor_recommendations_brand_fingerprint", "brand_id", "source_fingerprint"),
        Index("ix_advisor_recommendations_brand_status_created", "brand_id", "status", "created_at"),
        Index("ix_advisor_recommendations_brand_type_created", "brand_id", "record_type", "created_at"),
    )

    # P0-4B — brand_id's single-col index is redundant (the composites above lead
    # with brand_id); override TenantMixin's index=True to avoid a duplicate.
    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brands.id", ondelete="CASCADE"),
        nullable=False,
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(255), index=True)

    record_type: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="")

    status: Mapped[str] = mapped_column(String(16), index=True, default="not_started")
    impact_score: Mapped[int] = mapped_column(Integer, default=0)
    confidence: Mapped[int] = mapped_column(Integer, default=0)
    impact_category: Mapped[str | None] = mapped_column(String(16), nullable=True)

    observation: Mapped[str | None] = mapped_column(Text, nullable=True)
    root_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    why: Mapped[str | None] = mapped_column(Text, nullable=True)
    data_used: Mapped[list] = mapped_column(JSONB, default=list)
    expected_result: Mapped[str | None] = mapped_column(Text, nullable=True)

    source_surface: Mapped[str] = mapped_column(String(32))
    source_fingerprint: Mapped[str] = mapped_column(String(128), index=True)

    generator_hint: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    linked_asset_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    linked_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    parent_recommendation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )

    outcome_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    repeat_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)

    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    skipped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )


class AdvisorOutcome(Base, TimestampMixin):
    __tablename__ = "advisor_outcomes"
    __table_args__ = (
        Index(
            "ix_advisor_outcomes_brand_status_evaluate",
            "brand_id",
            "evaluation_status",
            "evaluate_after",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # P0-4B — add existing DB FK; drop redundant single-col index (composite above
    # leads with brand_id). No schema change.
    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brands.id", ondelete="CASCADE"),
        nullable=False,
    )
    recommendation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("advisor_recommendations.id", ondelete="CASCADE"),
        unique=True,
        index=True,
    )
    # Values: "pending" | "evaluated" | "insufficient_data" (17 chars). The
    # column must be wide enough for the longest value; varchar(32) leaves margin.
    evaluation_status: Mapped[str] = mapped_column(
        String(32), index=True, default="pending"
    )
    baseline_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    outcome_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    delta_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    effectiveness_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evaluate_after: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evaluated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AdvisorEffectivenessScore(Base, TimestampMixin):
    __tablename__ = "advisor_effectiveness_scores"
    __table_args__ = (
        UniqueConstraint(
            "brand_id",
            "dimension",
            "dimension_key",
            name="uq_advisor_effectiveness_brand_dim_key",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # P0-4B — add existing DB FK; drop redundant single-col index (the unique
    # constraint above leads with brand_id). No schema change.
    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE")
    )
    dimension: Mapped[str] = mapped_column(String(32))
    dimension_key: Mapped[str] = mapped_column(String(64))
    sample_size: Mapped[int] = mapped_column(Integer, default=0)
    success_rate: Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    avg_effectiveness: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_computed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AdvisorAgentReport(Base):
    __tablename__ = "advisor_agent_reports"
    __table_args__ = (
        Index(
            "ix_advisor_agent_reports_brand_type_period",
            "brand_id",
            "report_type",
            "period_end",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # P0-4B — add existing DB FK; drop redundant single-col index (composite above
    # leads with brand_id). report_type keeps its own index (genuine). No schema change.
    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE")
    )
    report_type: Mapped[str] = mapped_column(String(32), index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confidence: Mapped[int] = mapped_column(Integer, default=0)
    data_sources_used: Mapped[list] = mapped_column(JSONB, default=list)
    sections: Mapped[list] = mapped_column(JSONB, default=list)
    summary: Mapped[str] = mapped_column(Text, default="")
    recommendations: Mapped[list] = mapped_column(JSONB, default=list)
    ready: Mapped[bool] = mapped_column(default=False)
    setup_steps: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class AdvisorMemoryEvent(Base):
    __tablename__ = "advisor_memory_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    recommendation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("advisor_recommendations.id", ondelete="CASCADE"),
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
