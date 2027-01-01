"""P0-6A — notification_delivery (dispatcher history + idempotency).

Additive. Creates the ``notification_delivery`` table that the notifications
dispatcher writes one row to per (recipient user, category, channel, period).
``dedup_key`` is UNIQUE so a re-fired scheduler / retried job / concurrent
duplicate cannot double-deliver (the second INSERT fails closed).

Tenant columns (``organization_id`` NOT NULL + nullable ``brand_id``) are
explicit; this migration installs the **dormant** org-scoped
``rls_tenant_isolation_notification_delivery`` policy (matching the
``creative_recommendation`` precedent from 0090). RLS is NOT enabled/forced
here — activation stays the deliberate two-part process. Downgrade drops only
this policy + table (parent tables untouched).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from aicmo.db import rls
from alembic import op

revision: str = "0092_notification_delivery"
down_revision: str | None = "0091_creative_approval_dedup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "notification_delivery"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column(
            "organization_id",
            UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "brand_id",
            UUID(as_uuid=True),
            sa.ForeignKey("brands.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("dedup_key", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("recipient", sa.String(320), nullable=True),
        sa.Column("subject", sa.String(255), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("dedup_key", name="uq_notification_delivery_dedup"),
        sa.CheckConstraint(
            "status IN ('queued','sent','failed','suppressed','skipped')",
            name="ck_notification_delivery_status",
        ),
    )
    op.create_index("ix_notification_delivery_user", _TABLE, ["user_id", "created_at"])
    op.create_index("ix_notification_delivery_org", _TABLE, ["organization_id"])

    # Dormant org-scoped RLS policy (same migration — 17E.6 lesson). No ENABLE/FORCE.
    op.execute(rls.create_policy_sql(_TABLE))


def downgrade() -> None:
    op.execute(rls.drop_policy_sql(_TABLE))
    op.drop_index("ix_notification_delivery_org", table_name=_TABLE)
    op.drop_index("ix_notification_delivery_user", table_name=_TABLE)
    op.drop_table(_TABLE)
