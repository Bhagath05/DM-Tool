"""usage_event.generation_job_id — exact charge↔job correlation (P0-4F.17C)

Revision ID: 0087_usage_event_job_link
Revises: 0086_provider_operations
Create Date: 2026-12-07

Additive-only. Adds a NULLABLE ``generation_job_id`` to ``usage_event`` so an
internal usage charge can be correlated exactly to the generation job that
produced it (previously only heuristic via org+brand+kind+time). Legacy events
and non-generation usage keep NULL. ON DELETE SET NULL so deleting a job NEVER
destroys usage/billing history. Existing billing/reporting queries are unaffected
(they do not reference the new column).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "0087_usage_event_job_link"
down_revision: str | None = "0086_provider_operations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "usage_event",
        sa.Column("generation_job_id", UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_usage_event_generation_job",
        "usage_event",
        "generation_jobs",
        ["generation_job_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_usage_event_generation_job_id", "usage_event", ["generation_job_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_usage_event_generation_job_id", table_name="usage_event")
    op.drop_constraint("fk_usage_event_generation_job", "usage_event", type_="foreignkey")
    op.drop_column("usage_event", "generation_job_id")
