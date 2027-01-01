"""creative_recommendation — 1:1 creative extension of advisor_recommendations (P0-5C.1)

Revision ID: 0090_creative_recommendation
Revises: 0089_quota_reservation_rls
Create Date: 2026-12-09

Additive-only. Creates the ``creative_recommendation`` table (approved in P0-5B):
a thin 1:1 extension of ``advisor_recommendations`` (unique FK, CASCADE) that
stores ONLY creative-specific structured data — the typed asset reference
(``result_kind`` + ``result_id``), the anchoring ``generation_job_id``, and the
separate AI-recommended vs USER-selected variant keys. No generic recommendation
data is duplicated (that stays in ``advisor_recommendations``).

Tenant columns (``organization_id`` + ``brand_id``) are declared explicitly (not
via TenantMixin) to avoid auto-index autogen drift (QuotaReservation precedent),
and the table is registered in ``rls.ORG_SCOPED_TABLES`` — so this migration also
installs its **dormant** ``rls_tenant_isolation_creative_recommendation`` policy
in the SAME migration (the P0-4F.17E.6 lesson: every RLS_TABLES entry must have a
policy). RLS is NOT enabled/forced here; activation stays the deliberate two-part
op (``DB_RLS_ENABLED`` + ``scripts/rls_activate.py``). The helper functions exist
from 0032. Downgrade drops only this policy + table (parent tables untouched).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from aicmo.db import rls
from alembic import op

revision: str = "0090_creative_recommendation"
down_revision: str | None = "0089_quota_reservation_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "creative_recommendation"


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
            nullable=False,
        ),
        sa.Column(
            "advisor_recommendation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("advisor_recommendations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "generation_job_id",
            UUID(as_uuid=True),
            sa.ForeignKey("generation_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("result_kind", sa.String(16), nullable=False),
        sa.Column("result_id", UUID(as_uuid=True), nullable=False),
        sa.Column("recommended_variant_key", sa.String(128), nullable=True),
        sa.Column("selected_variant_key", sa.String(128), nullable=True),
        sa.Column("selected_by_user_id", UUID(as_uuid=True), nullable=True),
        sa.Column("selected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="ready"),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        # 1:1 extension of the parent recommendation.
        sa.UniqueConstraint("advisor_recommendation_id", name="uq_creative_recommendation_advisor"),
        sa.CheckConstraint(
            "result_kind IN ('content','ad','visual','campaign','strategy','creative_asset')",
            name="ck_creative_recommendation_result_kind",
        ),
        sa.CheckConstraint(
            "status IN ('draft','ready','superseded')",
            name="ck_creative_recommendation_status",
        ),
        sa.CheckConstraint(
            "selected_variant_key IS NULL "
            "OR (selected_by_user_id IS NOT NULL AND selected_at IS NOT NULL)",
            name="ck_creative_recommendation_selection_actor",
        ),
    )
    op.create_index("ix_creative_recommendation_job", _TABLE, ["generation_job_id"])
    op.create_index("ix_creative_recommendation_org", _TABLE, ["organization_id"])
    op.create_index("ix_creative_recommendation_brand_job", _TABLE, ["brand_id", "generation_job_id"])

    # Dormant org-scoped RLS policy (same migration — 17E.6 lesson). No ENABLE/FORCE.
    op.execute(rls.create_policy_sql(_TABLE))


def downgrade() -> None:
    op.execute(rls.drop_policy_sql(_TABLE))
    op.drop_index("ix_creative_recommendation_brand_job", table_name=_TABLE)
    op.drop_index("ix_creative_recommendation_org", table_name=_TABLE)
    op.drop_index("ix_creative_recommendation_job", table_name=_TABLE)
    op.drop_table(_TABLE)
