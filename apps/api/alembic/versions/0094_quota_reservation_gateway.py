"""quota_reservation — Creative Gateway job reference + user attribution (CS-4.3.2)

Revision ID: 0094_quota_reservation_gateway
Revises: 0093_creative_job_idempotency
Create Date: 2026-12-26

Lets a Creative Gateway job (``creative_generation_job``) own a quota reservation
in the EXISTING reservation table — no second reservation subsystem. Schema only:
no reservation is created by any code path yet (that is CS-4.3.3).

Upgrade (additive; one transaction):

* ``generation_job_id`` becomes nullable — catalog-only change; every existing row
  keeps its value.
* ``creative_generation_job_id`` UUID NULL → ``creative_generation_job(id)``
  ON DELETE CASCADE (the same lifecycle rule as the legacy job reference: a
  reservation is a transient hold; the durable consumption record is ``usage_event``).
* ``user_id`` UUID NULL → ``users(id)`` ON DELETE SET NULL (as ``usage_event.user_id``)
  — attribution for per-user daily limits. The gateway job's own ``user_id`` is an
  untyped string, so it cannot back a typed foreign key.
* ``ck_quota_reservation_one_job``: exactly one of the two job references is set.
  Existing rows all carry ``generation_job_id``, so they already satisfy it.
* ``uq_quota_reservation_creative_job``: one reservation per gateway job (NULLs are
  distinct, so legacy rows are unaffected) — mirrors ``uq_quota_reservation_job``.
* ``ix_quota_reservation_user_kind_created`` (partial, ``user_id IS NOT NULL``): the
  per-user daily usage lookup. Legacy rows (no user) are not indexed.
* ``usage_event.kind`` CHECK += ``image_generation``. No ``plan_quota`` rows are
  seeded: per the CS-4.3.2 decision the plan level is explicitly unlimited for this
  kind (missing row = unlimited) until finance sets values; the always-on per-user
  daily cap (CS-4.3.3) is the binding control.

Locking: ALTER TABLE takes brief ACCESS EXCLUSIVE locks on ``quota_reservation``
(and SHARE ROW EXCLUSIVE on the referenced tables for the new foreign keys); no table
is rewritten. ``quota_reservation`` arrives with 0088 in the same unmerged release
batch, so it is empty when this runs in production; plain (non-concurrent) DDL
inside the transaction is therefore safe and keeps the migration atomic.

Downgrade is non-destructive: it REFUSES (raises, changing nothing) while any gateway
reservation, user attribution or ``image_generation`` usage event exists, because
reversing would require deleting real reservation or usage data. With none present
it is the exact reverse of the upgrade. Policy (as for 0093): roll back application
code, not this schema, once gateway reservations exist.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "0094_quota_reservation_gateway"
down_revision: str | None = "0093_creative_job_idempotency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "quota_reservation"
_IMAGE_KIND = "image_generation"
# usage_event.kind values allowed before this revision (0033's eight + 0034's video kinds).
_KINDS_BEFORE_0094 = (
    "csv_upload",
    "lead_processed",
    "ai_recommendation",
    "creative_analysis",
    "campaign_analysis",
    "generation",
    "campaign",
    "lead",
    "video_generation",
    "video_second",
)


def _set_usage_kind_check(kinds: Sequence[str]) -> None:
    quoted = ", ".join(f"'{k}'" for k in kinds)
    op.execute("ALTER TABLE usage_event DROP CONSTRAINT IF EXISTS ck_usage_event_kind")
    op.execute(
        f"ALTER TABLE usage_event ADD CONSTRAINT ck_usage_event_kind CHECK (kind IN ({quoted}))"
    )


def upgrade() -> None:
    op.alter_column(_TABLE, "generation_job_id", existing_type=UUID(as_uuid=True), nullable=True)
    op.add_column(
        _TABLE, sa.Column("creative_generation_job_id", UUID(as_uuid=True), nullable=True)
    )
    op.add_column(_TABLE, sa.Column("user_id", UUID(as_uuid=True), nullable=True))
    # Explicit names equal to PostgreSQL's defaults, matching how 0088 created the
    # table's other (unnamed) foreign keys.
    op.create_foreign_key(
        "quota_reservation_creative_generation_job_id_fkey",
        _TABLE,
        "creative_generation_job",
        ["creative_generation_job_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "quota_reservation_user_id_fkey", _TABLE, "users", ["user_id"], ["id"], ondelete="SET NULL"
    )
    op.create_check_constraint(
        "ck_quota_reservation_one_job",
        _TABLE,
        "num_nonnulls(generation_job_id, creative_generation_job_id) = 1",
    )
    op.create_unique_constraint(
        "uq_quota_reservation_creative_job", _TABLE, ["creative_generation_job_id"]
    )
    op.create_index(
        "ix_quota_reservation_user_kind_created",
        _TABLE,
        ["user_id", "usage_kind", "created_at"],
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    _set_usage_kind_check((*_KINDS_BEFORE_0094, _IMAGE_KIND))


def downgrade() -> None:
    bind = op.get_bind()
    # Block concurrent writers so the emptiness checks below stay true until commit.
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute("LOCK TABLE usage_event IN SHARE MODE")
    blockers = {
        "gateway reservations": bind.execute(
            sa.text(
                "SELECT count(*) FROM quota_reservation WHERE creative_generation_job_id IS NOT NULL"
            )
        ).scalar_one(),
        "user-attributed reservations": bind.execute(
            sa.text("SELECT count(*) FROM quota_reservation WHERE user_id IS NOT NULL")
        ).scalar_one(),
        f"{_IMAGE_KIND} usage events": bind.execute(
            sa.text("SELECT count(*) FROM usage_event WHERE kind = :k"), {"k": _IMAGE_KIND}
        ).scalar_one(),
    }
    present = {name: n for name, n in blockers.items() if n}
    if present:
        detail = ", ".join(f"{n} {name}" for name, n in present.items())
        raise RuntimeError(
            "Refusing to downgrade 0094: reversing it would delete real reservation/usage "
            f"data ({detail}). Roll back application code instead; keep this schema."
        )
    _set_usage_kind_check(_KINDS_BEFORE_0094)
    op.drop_index("ix_quota_reservation_user_kind_created", table_name=_TABLE)
    op.drop_constraint("uq_quota_reservation_creative_job", _TABLE, type_="unique")
    op.drop_constraint("ck_quota_reservation_one_job", _TABLE, type_="check")
    op.drop_constraint("quota_reservation_user_id_fkey", _TABLE, type_="foreignkey")
    op.drop_constraint(
        "quota_reservation_creative_generation_job_id_fkey", _TABLE, type_="foreignkey"
    )
    op.drop_column(_TABLE, "user_id")
    op.drop_column(_TABLE, "creative_generation_job_id")
    op.alter_column(_TABLE, "generation_job_id", existing_type=UUID(as_uuid=True), nullable=False)
