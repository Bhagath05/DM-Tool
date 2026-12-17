"""rls_tenant_isolation_quota_reservation — complete RLS policy coverage (P0-4F.17E.6, resolves F-9)

Revision ID: 0089_quota_reservation_rls
Revises: 0088_quota_reservation
Create Date: 2026-12-09

Additive-only. P0-4F.17E.3 added ``quota_reservation`` to
``rls.ORG_SCOPED_TABLES`` (it is tenant-owned capacity data — ``organization_id``
is NOT NULL and authoritative), but its creating migration (``0088``) did not
install the matching tenant-isolation policy. So 28 of 29 ``rls.RLS_TABLES`` had
a ``rls_tenant_isolation_*`` policy and
``tests/rls/test_rls_policies.py::test_real_policies_installed_by_migration``
failed (finding **F-9** from P0-4F.17E.5).

This installs the missing policy using the canonical org-scoped predicate from
``aicmo.db.rls`` — exactly as migrations ``0032``/``0035`` install policies for
their own tenant tables (``op.execute(rls.create_policy_sql(table))``). The
predicate is ``(app_rls_bypassed() OR organization_id = app_current_org())``, so
it fails closed when no org context is set and honours the documented bypass for
authorized cross-tenant service/maintenance paths.

The policy is **DORMANT**: RLS is NOT enabled/forced here. Activation remains the
deliberate two-part op (``DB_RLS_ENABLED=true`` + ``scripts/rls_activate.py``),
unchanged by this migration. The helper functions (``app_current_org`` etc.)
already exist from ``0032``. No table structure and no quota-reservation
semantics change. Downgrade drops ONLY this policy.

The revision id is kept <=32 chars to fit ``alembic_version.version_num`` (pinned
by ``tests/db/test_migration_revisions.py``).
"""

from __future__ import annotations

from collections.abc import Sequence

from aicmo.db import rls
from alembic import op

revision: str = "0089_quota_reservation_rls"
down_revision: str | None = "0088_quota_reservation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "quota_reservation"


def upgrade() -> None:
    # Idempotent DROP-then-CREATE POLICY (create_policy_sql). DORMANT — no
    # ENABLE/FORCE ROW LEVEL SECURITY (activation stays a separate ops action).
    op.execute(rls.create_policy_sql(_TABLE))


def downgrade() -> None:
    op.execute(rls.drop_policy_sql(_TABLE))
