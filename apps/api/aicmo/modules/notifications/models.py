"""Phase 10.2b — ORM for notification_preference.

One row per explicit toggle. The composite primary key
(user_id, organization_id, category, channel) makes this trivially
upsertable via ON CONFLICT — no surrogate id, no extra unique index.

Defaults are NOT stored. A user with all-defaults has zero rows; the
service layer materialises the 18-cell matrix by overlaying stored
rows on `catalog.default_for(category, channel)`. This means:
  - Storage scales with diverged-from-default cells, not user count.
  - Adding a new category/channel needs no backfill.
  - "Reset to defaults" is just `DELETE WHERE user_id=? AND org_id=?`.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base


class NotificationPreference(Base):
    __tablename__ = "notification_preference"
    # P0-4B — declare existing DB indexes (no schema change).
    __table_args__ = (
        Index("ix_notification_preference_dispatch", "category", "channel", "enabled"),
        Index("ix_notification_preference_organization_id", "organization_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    category: Mapped[str] = mapped_column(String(32), primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="user"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    def __repr__(self) -> str:
        return (
            f"<NotificationPreference user={self.user_id} org={self.organization_id} "
            f"{self.category}/{self.channel}={self.enabled}>"
        )


# Delivery status lifecycle (terminal except `queued`):
#   queued     — row claimed; a send attempt is in progress
#   sent       — the channel accepted the message
#   failed     — permanently undeliverable after the bounded retry policy
#   suppressed — recipient is on the suppression list (prior hard bounce)
#   skipped    — not attempted on purpose (channel unconfigured, or the user's
#                preference for this (category, channel) is off / paused)
DELIVERY_STATUSES = ("queued", "sent", "failed", "suppressed", "skipped")


class NotificationDelivery(Base):
    """P0-6A — one delivery record per dispatched notification attempt.

    The notifications *dispatcher* writes exactly one row per
    (recipient user, category, channel, period). ``dedup_key`` is UNIQUE, so a
    re-fired scheduler, a retried job, or a concurrent duplicate can **never**
    double-deliver: the second INSERT fails closed and the caller treats the
    pre-existing row as authoritative. Org-scoped (``organization_id`` NOT NULL)
    and RLS-ready (dormant policy in migration 0092), matching the
    ``creative_recommendation`` precedent. Never stores message bodies, tokens,
    or SMTP credentials — only routing + status metadata.
    """

    __tablename__ = "notification_delivery"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uq_notification_delivery_dedup"),
        Index("ix_notification_delivery_user", "user_id", "created_at"),
        Index("ix_notification_delivery_org", "organization_id"),
        CheckConstraint(
            "status IN ('queued','sent','failed','suppressed','skipped')",
            name="ck_notification_delivery_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("brands.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    # Idempotency identity, e.g. "weekly_digest:email:<user_id>:<period>".
    dedup_key: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="queued")
    # The address/handle the message went to (the user's OWN account email) — for
    # delivery history. Never a third-party or client-supplied recipient.
    recipient: Mapped[str | None] = mapped_column(String(320), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, onupdate=func.now()
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return (
            f"<NotificationDelivery user={self.user_id} {self.category}/{self.channel} "
            f"status={self.status}>"
        )
