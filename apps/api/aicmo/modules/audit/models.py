from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, desc, func, text
from sqlalchemy.dialects.postgresql import INET, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base


class AuditEvent(Base):
    """One row per administrative mutation.

    No TimestampMixin — `occurred_at` is the only time we care about,
    and audit rows are immutable (no `updated_at` ever).
    """

    __tablename__ = "audit_events"
    # P0-4B — declare existing DB indexes (desc + partial; no schema change).
    __table_args__ = (
        Index("ix_audit_events_action_occurred", "action", desc("occurred_at")),
        Index("ix_audit_events_actor", "actor_user_id"),
        Index("ix_audit_events_actor_occurred", "actor_user_id", desc("occurred_at")),
        Index("ix_audit_events_brand", "brand_id", postgresql_where=text("(brand_id IS NOT NULL)")),
        Index("ix_audit_events_org_occurred", "organization_id", desc("occurred_at")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
    )
    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("brands.id", ondelete="SET NULL"),
        nullable=True,
    )
    actor_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id")
    )
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    before: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(INET, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default="{}"
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
