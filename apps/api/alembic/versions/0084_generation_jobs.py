"""generation_jobs — generic async generation jobs (P0-2A)

Revision ID: 0084_generation_jobs
Revises: 0083_creative_generation_job
Create Date: 2026-11-16

One reusable, kind-discriminated table that moves expensive LLM generation off
the API request path onto the ARQ worker. Postgres is the source of truth for
job status + results; Redis is only the transport. Piloted for content; the
``kind`` column + JSONB payload extend it to ads/visuals/campaign/strategy
without new tables. The partial unique index gives DB-enforced idempotency:
at most one ACTIVE (queued/running) job per (brand, idempotency_key).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision: str = "0084_generation_jobs"
down_revision: str | None = "0083_creative_generation_job"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "generation_jobs",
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
        sa.Column("created_by_user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("member_id", UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("idempotency_key", sa.String(100), nullable=True),
        sa.Column("request_payload", JSONB(), nullable=False),
        sa.Column("result_content_id", UUID(as_uuid=True), nullable=True),
        sa.Column("result_summary", JSONB(), nullable=True),
        sa.Column("error_category", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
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
    )
    op.create_index("ix_generation_jobs_organization_id", "generation_jobs", ["organization_id"])
    op.create_index("ix_generation_jobs_brand_id", "generation_jobs", ["brand_id"])
    op.create_index("ix_generation_jobs_status", "generation_jobs", ["status"])
    op.create_index("ix_generation_jobs_brand_status", "generation_jobs", ["brand_id", "status"])
    # DB-enforced idempotency — at most one active job per (brand, key).
    op.create_index(
        "uq_generation_jobs_active_idem",
        "generation_jobs",
        ["brand_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running') AND idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_generation_jobs_active_idem", table_name="generation_jobs")
    op.drop_index("ix_generation_jobs_brand_status", table_name="generation_jobs")
    op.drop_index("ix_generation_jobs_status", table_name="generation_jobs")
    op.drop_index("ix_generation_jobs_brand_id", table_name="generation_jobs")
    op.drop_index("ix_generation_jobs_organization_id", table_name="generation_jobs")
    op.drop_table("generation_jobs")
