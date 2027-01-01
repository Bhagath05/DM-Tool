"""quota_reservation — atomic quota reservation (P0-4F.17E.3, resolves F-4)

Revision ID: 0088_quota_reservation
Revises: 0087_usage_event_job_link
Create Date: 2026-12-08

Additive-only. One new table recording capacity RESERVED for an accepted
generation job (concept A), kept separate from committed usage (UsageEvent, B)
and provider operations (C). A reservation is never a usage charge. Created
atomically with the job under a per-(org, kind, period) advisory lock; settled on
success, released on a certain non-consuming failure, retained for ambiguous
provider outcomes. ``UNIQUE(generation_job_id)`` enforces one reservation per job
(idempotent re-dispatch). Does NOT touch existing tables. New empty table → plain
(non-concurrent) index creation is safe. Downgrade removes ONLY this table.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "0088_quota_reservation"
down_revision: str | None = "0087_usage_event_job_link"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quota_reservation",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column(
            "organization_id",
            UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # Informational only — quota is org-level; SET NULL so a brand delete
        # never destroys the reservation (its job FK governs its lifecycle).
        sa.Column(
            "brand_id",
            UUID(as_uuid=True),
            sa.ForeignKey("brands.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "generation_job_id",
            UUID(as_uuid=True),
            sa.ForeignKey("generation_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("usage_kind", sa.String(32), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("state", sa.String(32), nullable=False, server_default="active"),
        sa.Column("reconcile_reason", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True),
        # One reservation per job (idempotency).
        sa.UniqueConstraint("generation_job_id", name="uq_quota_reservation_job"),
        sa.CheckConstraint("quantity > 0", name="ck_quota_reservation_qty_positive"),
        sa.CheckConstraint(
            "period_end IS NULL OR period_end > period_start",
            name="ck_quota_reservation_period_valid",
        ),
        sa.CheckConstraint(
            "state IN ('active','settled','released','expired','reconciliation_required')",
            name="ck_quota_reservation_state_valid",
        ),
    )
    op.create_index(
        "ix_quota_reservation_org_kind_period_state",
        "quota_reservation",
        ["organization_id", "usage_kind", "period_start", "state"],
    )


def downgrade() -> None:
    op.drop_index("ix_quota_reservation_org_kind_period_state", table_name="quota_reservation")
    op.drop_table("quota_reservation")
