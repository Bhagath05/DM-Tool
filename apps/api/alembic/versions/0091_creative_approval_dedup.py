"""agent_action_approvals — dedup active creative-variant proposals (P0-5E.3, G2)

Revision ID: 0091_creative_approval_dedup
Revises: 0090_creative_recommendation
Create Date: 2026-12-15

Additive-only. Adds a PARTIAL UNIQUE index enforcing that at most one ACTIVE
(pending/approved) ``publish_creative_variant`` proposal exists per exact action
(``action_fingerprint``) — so duplicate creative approval requests cannot create
duplicate active approvals, even under concurrency. The index is tool-scoped and
status-scoped: it NEVER affects any other consequential tool's proposals, and a
TERMINAL proposal (rejected/expired/executed/failed) never blocks a new one.

Application-level checking is insufficient alone: two concurrent requests could
both read "no existing proposal" and both insert. A DB partial-unique index makes
the second insert fail atomically; the service recovers the winner. Mirrors the
declaration on the ORM model. Downgrade drops only this index.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0091_creative_approval_dedup"
down_revision: str | None = "0090_creative_recommendation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "uq_agent_action_creative_active_fp"
_TABLE = "agent_action_approvals"


def upgrade() -> None:
    op.create_index(
        _INDEX,
        _TABLE,
        ["action_fingerprint"],
        unique=True,
        postgresql_where=sa.text(
            "tool_name = 'publish_creative_variant' AND status IN ('pending', 'approved')"
        ),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
