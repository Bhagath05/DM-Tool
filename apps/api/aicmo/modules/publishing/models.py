"""Publishing pipeline ORM — assets, calendar, publish log."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TenantMixin, TimestampMixin


class ContentAsset(Base, TimestampMixin, TenantMixin):
    """Unified registry for publishable generated assets."""

    __tablename__ = "content_assets"
    # P0-4B — declare existing DB (custom-named) indexes; drop the redundant
    # default-named single-col brand_id + recommendation_id indexes via overrides.
    __table_args__ = (
        Index("ix_content_assets_brand", "brand_id"),
        Index("ix_content_assets_recommendation", "recommendation_id"),
        Index("ix_content_assets_source", "source_table", "source_id"),
    )

    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE"), nullable=False
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[str] = mapped_column(String(255), index=True)
    recommendation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("advisor_recommendations.id", ondelete="SET NULL"),
        nullable=True,
    )
    asset_type: Mapped[str] = mapped_column(String(32), index=True)
    source_table: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    status: Mapped[str] = mapped_column(
        String(16), default="draft", server_default="draft", index=True
    )
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")


class ScheduledPost(Base, TimestampMixin, TenantMixin):
    """Calendar row — one scheduled publish attempt."""

    __tablename__ = "scheduled_posts"
    # P0-4B — declare existing DB indexes; drop redundant default-named single-col
    # brand_id index (custom-named ix_scheduled_posts_brand exists) and
    # publish_status index (composite ix_scheduled_posts_due leads with it).
    __table_args__ = (
        Index("ix_scheduled_posts_brand", "brand_id"),
        Index("ix_scheduled_posts_due", "publish_status", "scheduled_at"),
        Index("ix_scheduled_posts_social_asset_id", "social_asset_id"),
    )

    brand_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE"), nullable=False
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[str] = mapped_column(String(255), index=True)
    content_asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("content_assets.id", ondelete="CASCADE"),
        index=True,
    )
    recommendation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("advisor_recommendations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    platform: Mapped[str] = mapped_column(String(32), index=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    publish_status: Mapped[str] = mapped_column(
        String(16), default="draft", server_default="draft"
    )
    platform_post_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    social_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("social_assets.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Phase 6.4 — enterprise queue lifecycle.
    # next_attempt_at gates retries with exponential backoff (the due-query
    # skips a failed row until this passes) so a failing platform isn't hammered
    # every cron minute.
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Approval gate — the cron refuses to publish a post that requires approval
    # and isn't approved. "not_required" (default) keeps existing posts flowing.
    approval_status: Mapped[str] = mapped_column(
        String(20), default="not_required", server_default="not_required", index=True
    )
    approval_required: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    reviewed_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approval_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The IANA timezone the operator scheduled in (scheduled_at stays UTC).
    schedule_timezone: Mapped[str | None] = mapped_column(String(48), nullable=True)


class PublishEvent(Base):
    """Append-only publish audit log."""

    __tablename__ = "publish_events"
    # P0-4B — declare existing DB (custom-named) index; drop the redundant
    # default-named single-col scheduled_post_id index via the override below.
    __table_args__ = (
        Index("ix_publish_events_scheduled_post", "scheduled_post_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    scheduled_post_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("scheduled_posts.id", ondelete="CASCADE"),
    )
    event_type: Mapped[str] = mapped_column(String(32))
    detail: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default="now()"
    )
