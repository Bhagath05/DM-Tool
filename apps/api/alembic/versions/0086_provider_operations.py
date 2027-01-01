"""provider_operations — durable provider-operation ledger (P0-4F.17C)

Revision ID: 0086_provider_operations
Revises: 0085_missing_tenant_indexes
Create Date: 2026-12-07

Additive-only. One new table recording the lifecycle of each logical external
provider operation within a generation job (created→submitted→succeeded|failed|
unknown→reconciliation_required). Enables recovery WITHOUT silently re-invoking a
paid provider, plus operator reconciliation. Stores NO prompts/responses/
credentials. Does NOT touch existing tables. The table is brand-new and empty, so
plain (non-concurrent) index creation is safe.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "0086_provider_operations"
down_revision: str | None = "0085_missing_tenant_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "provider_operations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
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
            nullable=False,
        ),
        sa.Column(
            "generation_job_id",
            UUID(as_uuid=True),
            sa.ForeignKey("generation_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("operation", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("state", sa.String(32), nullable=False, server_default="created"),
        sa.Column("provider_reference", sa.String(128), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        # One logical operation per (job, operation): provider/model are NOT part
        # of the boundary, so a routing change can never fork a 2nd paid op.
        sa.UniqueConstraint(
            "generation_job_id", "operation", name="uq_provider_operations_job_op"
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_provider_operations_idem"),
    )
    # TenantMixin declares index=True on organization_id/brand_id → match it.
    op.create_index(
        "ix_provider_operations_organization_id", "provider_operations", ["organization_id"]
    )
    op.create_index(
        "ix_provider_operations_brand_id", "provider_operations", ["brand_id"]
    )
    op.create_index(
        "ix_provider_operations_job", "provider_operations", ["generation_job_id"]
    )
    op.create_index(
        "ix_provider_operations_brand_state", "provider_operations", ["brand_id", "state"]
    )
    # Hot path for the recovery sweep + operator reconciliation (open states only).
    op.create_index(
        "ix_provider_operations_open_state",
        "provider_operations",
        ["state", "updated_at"],
        postgresql_where=sa.text(
            "state IN ('submitted', 'unknown', 'reconciliation_required')"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_provider_operations_open_state", table_name="provider_operations")
    op.drop_index("ix_provider_operations_brand_state", table_name="provider_operations")
    op.drop_index("ix_provider_operations_job", table_name="provider_operations")
    op.drop_index("ix_provider_operations_brand_id", table_name="provider_operations")
    op.drop_index("ix_provider_operations_organization_id", table_name="provider_operations")
    op.drop_table("provider_operations")
