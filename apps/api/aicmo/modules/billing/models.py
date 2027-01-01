"""Phase 10.2e — ORM for subscription / invoice / usage_event / upgrade_request.

Each model mirrors its migration column-for-column. Documentation about
WHY columns are NULLABLE or carry CHECK constraints lives in the
migration file (0027_billing.py) — keep the ORM thin.

Boundary rule (mirrors security + team modules): no `relationship()`
joins declared. Each table is queried by org_id directly. A future
"give me the org's invoices" path uses an explicit `select(Invoice)`,
never a lazy attribute access — prevents surprise SQL during a
serialisation of the unrelated organization row.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base


class Subscription(Base):
    __tablename__ = "subscription"
    # P0-4B — declare existing DB FK + index (no schema change).
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_slug"], ["plan.slug"], name="fk_subscription_plan", ondelete="RESTRICT"
        ),
        Index("ix_subscription_plan_slug", "plan_slug"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    plan_slug: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="early_access"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="active"
    )
    period_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    trial_ends_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    canceled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    external_subscription_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    external_customer_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True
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
            f"<Subscription org={self.organization_id} plan={self.plan_slug} "
            f"status={self.status}>"
        )


class Invoice(Base):
    __tablename__ = "invoice"
    # P0-4B — declare existing DB indexes (no schema change).
    __table_args__ = (
        Index("ix_invoice_org_status", "organization_id", "status", desc("period_end")),
        Index("ix_invoice_subscription_id", "subscription_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("subscription.id", ondelete="SET NULL"),
        nullable=True,
    )
    number: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_total_cents: Mapped[int] = mapped_column(
        BigInteger, nullable=False
    )
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default="USD"
    )
    period_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    period_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    external_invoice_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True
    )
    hosted_invoice_url: Mapped[str | None] = mapped_column(
        Text, nullable=True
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


class UsageEvent(Base):
    __tablename__ = "usage_event"
    # P0-4B — declare existing DB indexes (no schema change).
    __table_args__ = (
        Index("ix_usage_event_brand_id", "brand_id"),
        Index("ix_usage_event_org_kind_time", "organization_id", "kind", desc("occurred_at")),
        Index("ix_usage_event_user_id", "user_id"),
        # P0-4F.17C — exact charge↔generation-job correlation.
        Index("ix_usage_event_generation_job_id", "generation_job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("brands.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    event_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB(),
        nullable=False,
        server_default="{}",
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    # P0-4F.17C — exact correlation to the generation job that produced this
    # charge. Nullable: legacy events and non-generation usage have none. SET
    # NULL on job deletion so usage/billing history is never destroyed.
    generation_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )


class BillingUpgradeRequest(Base):
    __tablename__ = "billing_upgrade_request"
    # P0-4B — declare existing DB FKs + indexes (no schema change).
    __table_args__ = (
        ForeignKeyConstraint(
            ["current_plan_slug"], ["plan.slug"],
            name="fk_upgrade_request_current_plan", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["requested_plan_slug"], ["plan.slug"],
            name="fk_upgrade_request_requested_plan", ondelete="RESTRICT",
        ),
        Index("ix_billing_upgrade_request_current_plan_slug", "current_plan_slug"),
        Index("ix_billing_upgrade_request_requested_by_user_id", "requested_by_user_id"),
        Index("ix_billing_upgrade_request_requested_plan_slug", "requested_plan_slug"),
        Index("ix_upgrade_request_org_status", "organization_id", "status", desc("created_at")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    requested_plan_slug: Mapped[str] = mapped_column(
        String(32), nullable=False
    )
    current_plan_slug: Mapped[str] = mapped_column(
        String(32), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending"
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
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


# ---------------------------------------------------------------------
#  Quota reservation (P0-4F.17E.3 — atomic quota, resolves F-4)
# ---------------------------------------------------------------------

# Lifecycle. active -> settled | released | expired | reconciliation_required.
QR_ACTIVE = "active"
QR_SETTLED = "settled"
QR_RELEASED = "released"
QR_EXPIRED = "expired"
QR_RECONCILIATION_REQUIRED = "reconciliation_required"
QUOTA_RESERVATION_STATES = (
    QR_ACTIVE,
    QR_SETTLED,
    QR_RELEASED,
    QR_EXPIRED,
    QR_RECONCILIATION_REQUIRED,
)
# States that HOLD capacity (counted against the quota). A settled reservation's
# consumption is counted as a UsageEvent instead (so it is NOT counted here —
# avoids double-counting A+B); released/expired have freed their capacity.
QUOTA_RESERVATION_COUNTED = (QR_ACTIVE, QR_RECONCILIATION_REQUIRED)


class QuotaReservation(Base):
    """Capacity reserved for an accepted generation job (P0-4F.17E.3).

    Concept **A** — a reservation, kept strictly separate from committed usage
    (**B** = ``UsageEvent``) and the provider operation (**C** = ``ProviderOperation``).
    A reservation is NOT a usage charge and never creates a ``UsageEvent``. It is
    created atomically with the job under a per-(org, kind, period) advisory lock,
    settled (A→settled) in the same transaction as the asset + the single
    ``UsageEvent`` on success, released on a certain non-consuming failure, and
    RETAINED (``reconciliation_required``) for an UNKNOWN/ambiguous provider
    outcome (never released on a timeout alone).

    Operational, not billing audit: the durable consumption record is the
    ``UsageEvent`` (preserved on job deletion via SET NULL). CASCADE here is safe
    — a reservation is a transient hold tied to its job's lifecycle.
    """

    __tablename__ = "quota_reservation"
    __table_args__ = (
        # Idempotency: exactly one reservation per job → a retried / duplicate /
        # recovered submission can never reserve twice.
        UniqueConstraint("generation_job_id", name="uq_quota_reservation_job"),
        # CS-4.3.2 (0094) — the same guarantee for a Creative Gateway job; NULLs are
        # distinct, so each constraint only constrains its own kind of job.
        UniqueConstraint("creative_generation_job_id", name="uq_quota_reservation_creative_job"),
        # Exactly one owning job: a legacy generation job OR a gateway job.
        CheckConstraint(
            "num_nonnulls(generation_job_id, creative_generation_job_id) = 1",
            name="ck_quota_reservation_one_job",
        ),
        CheckConstraint("quantity > 0", name="ck_quota_reservation_qty_positive"),
        CheckConstraint(
            "period_end IS NULL OR period_end > period_start",
            name="ck_quota_reservation_period_valid",
        ),
        CheckConstraint(
            "state IN ('active','settled','released','expired','reconciliation_required')",
            name="ck_quota_reservation_state_valid",
        ),
        # Hot path: remaining-capacity aggregate for (org, kind, period).
        Index(
            "ix_quota_reservation_org_kind_period_state",
            "organization_id",
            "usage_kind",
            "period_start",
            "state",
        ),
        # CS-4.3.2 (0094) — per-user daily usage lookup (SUM(quantity) for a user +
        # kind since a day boundary). Partial: legacy rows carry no user.
        Index(
            "ix_quota_reservation_user_kind_created",
            "user_id",
            "usage_kind",
            "created_at",
            postgresql_where=text("user_id IS NOT NULL"),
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
    # Informational only — quota is org-level; nullable + SET NULL.
    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("brands.id", ondelete="SET NULL"), nullable=True
    )
    # The owning job — exactly one of these two (ck_quota_reservation_one_job).
    generation_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="CASCADE"),
        nullable=True,
    )
    creative_generation_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("creative_generation_job.id", ondelete="CASCADE"),
        nullable=True,
    )
    # CS-4.3.2 — who the reservation is attributed to (per-user daily limits). Set
    # by server code from the authenticated tenant, never from client input.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    usage_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    # The quota period this reservation counts against (fixed at creation).
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=QR_ACTIVE
    )
    reconcile_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
