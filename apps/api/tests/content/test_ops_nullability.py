"""P0-4F.17E.4B — content-ops ORM↔DB nullability reconciliation.

Pins the ORM metadata to the historical (migration 0058) DB schema: the
content-ops ``brand_id`` columns are NULLABLE (Stage-2 deferral), while
``organization_id`` stays NOT NULL. Pure metadata inspection — no DB needed.
Guards against a future TenantMixin re-inheritance silently re-introducing the
NOT-NULL drift that ``alembic check`` would then flag.
"""

from __future__ import annotations

import pytest

# Register every ORM model on Base.metadata (the authoritative registry).
import aicmo.db.registry  # noqa: F401
from aicmo.db.base import Base

_CONTENT_OPS_TABLES = (
    "content_folders",      # pre-existing precedent
    "content_versions",
    "content_comments",
    "content_review_events",
)


def _col(table: str, name: str):
    return Base.metadata.tables[table].columns[name]


@pytest.mark.parametrize("table", _CONTENT_OPS_TABLES)
def test_brand_id_is_nullable(table):
    """brand_id is nullable on every content-ops table (matches the 0058 DB)."""
    assert _col(table, "brand_id").nullable is True


@pytest.mark.parametrize("table", _CONTENT_OPS_TABLES)
def test_organization_id_is_not_null(table):
    """organization_id stays NOT NULL (no drift there)."""
    assert _col(table, "organization_id").nullable is False


@pytest.mark.parametrize(
    "table", ("content_versions", "content_comments", "content_review_events")
)
def test_brand_id_fk_target_and_cascade_unchanged(table):
    """The override preserves the FK → brands with ON DELETE CASCADE + index."""
    col = _col(table, "brand_id")
    fks = list(col.foreign_keys)
    assert len(fks) == 1
    fk = fks[0]
    assert fk.column.table.name == "brands"
    assert fk.column.name == "id"
    assert fk.ondelete == "CASCADE"
    assert col.index is True


def test_registry_includes_all_affected_models():
    """The registry registers every affected content-ops table."""
    for t in _CONTENT_OPS_TABLES:
        assert t in Base.metadata.tables


def test_orm_matches_expected_historical_nullability():
    """Composite assertion mirroring the resolved `alembic check` state:
    brand_id NULLABLE, organization_id NOT NULL, across the content-ops tables."""
    expected = {t: {"brand_id": True, "organization_id": False} for t in _CONTENT_OPS_TABLES}
    actual = {
        t: {
            "brand_id": _col(t, "brand_id").nullable,
            "organization_id": _col(t, "organization_id").nullable,
        }
        for t in _CONTENT_OPS_TABLES
    }
    assert actual == expected
