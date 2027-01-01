"""creative_generation_job — request idempotency columns + unique index (CS-4.1b.1)

Revision ID: 0093_creative_job_idempotency
Revises: 0092_notification_delivery
Create Date: 2026-12-23

Additive only. Prepares server-side duplicate-request protection for the Creative
Studio image gateway (design: docs/production/CS-4.1b.0_SERVER_SIDE_IDEMPOTENCY_DESIGN.md).

* ``idempotency_key VARCHAR(100) NULL`` — the client's per-Generate key (same type
  as ``generation_jobs.idempotency_key``). NULL = a keyless / pre-CS-4.1b request.
* ``request_fingerprint VARCHAR(128) NULL`` — a versioned one-way SHA-256 of the
  canonical request (e.g. ``v1:<64 hex>``), never raw prompt text. 128 follows the
  repo's versioned-fingerprint convention (``advisor_recommendations.source_fingerprint``).
* ``uq_creative_generation_job_idem`` — UNIQUE ``(organization_id, brand_id,
  idempotency_key) WHERE idempotency_key IS NOT NULL``.

Both columns are nullable with no default, so ``ADD COLUMN`` is a catalog-only change:
no table rewrite, every existing row stays valid (both columns NULL), and keyless
generations keep working unchanged. Nothing writes these columns yet — the service
integration is CS-4.1b.3.

All lifecycle states are covered
--------------------------------
Unlike ``uq_generation_jobs_active_idem`` (0084, active jobs only) the predicate has
NO status condition: a key bound to a running, recovering, succeeded, failed or
outcome-unknown job can never create a second job — and therefore never a second
PAID generation.

Concurrent build, rerun-safety and crash recovery (0085 pattern)
----------------------------------------------------------------
``env.py`` runs the whole upgrade in ONE transaction, and ``CREATE INDEX
CONCURRENTLY`` must run outside it, so ``autocommit_block()`` COMMITS everything
before it — including the ``ADD COLUMN``s below. If the index build then fails, the
columns are already committed while ``alembic_version`` is not advanced, so a rerun
re-executes this whole ``upgrade()``. Therefore every step verifies the catalog first:

* **Columns** absent → add; present with the exact intended type/nullability/default
  → keep (left by an interrupted run); present with anything else → abort loudly.
* **Index** valid + ready + matching → keep; matching but invalid / not ready (an
  interrupted CONCURRENTLY build) → ``DROP INDEX CONCURRENTLY`` and rebuild; same name
  with a different definition → abort loudly (never adopt or overwrite a foreign
  index); absent → build. After building, the index is re-read and must be valid,
  ready and an exact match, otherwise the migration fails (never a silently missing
  or invalid index).
* A session-level advisory lock rejects a second concurrent runner; ``lock_timeout``
  bounds lock waits (so ``ADD COLUMN`` never queues production traffic behind a long
  transaction); ``statement_timeout`` is disabled so a legitimate build is never
  killed into an invalid index.

Recovery runbook — the recovery path is RE-RUN ``alembic upgrade``:

* Interrupted before/during the index build: version stays 0092; columns may exist
  (kept) and an invalid index may exist (dropped + rebuilt) on rerun.
* Build failed on a uniqueness violation: impossible on a fresh deploy (no code writes
  keys yet); if it happens, the error names the index — resolve duplicate keyed rows,
  then re-run.
* Same-name conflicting index or column: upgrade aborts untouched; an operator must
  inspect and resolve, then re-run.

Inspect with::

    SELECT c.relname, i.indisvalid, i.indisready, pg_get_indexdef(i.indexrelid)
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE c.relname = 'uq_creative_generation_job_idem';

Downgrade
---------
Drops the index (CONCURRENTLY, ownership-checked) and then the two columns. WARNING:
downgrading after keyed requests have been accepted DISCARDS the stored keys and
fingerprints and removes the database-enforced duplicate protection — a later retry
of an old key would be treated as a new (paid) generation. Never run it in production
except as a deliberate, reviewed rollback.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0093_creative_job_idempotency"
down_revision: str | None = "0092_notification_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_SCHEMA = "public"
_TABLE = "creative_generation_job"
_INDEX = "uq_creative_generation_job_idem"
_INDEX_COLUMNS: tuple[str, ...] = ("organization_id", "brand_id", "idempotency_key")
_PREDICATE = "idempotency_key IS NOT NULL"
# (column, varchar length) — both nullable, no default.
_COLUMNS: tuple[tuple[str, int], ...] = (("idempotency_key", 100), ("request_fingerprint", 128))
# Stable session-level advisory-lock key for THIS migration (0085 uses 408_500_085).
_ADVISORY_LOCK_KEY = 408_500_093
_LOCK_TIMEOUT = "5s"


_INDEX_INSPECT = sa.text(
    """
    SELECT
        t.relname                               AS table_name,
        am.amname                               AS method,
        i.indisunique                           AS is_unique,
        i.indisvalid                            AS is_valid,
        i.indisready                            AS is_ready,
        pg_get_expr(i.indpred, i.indrelid)      AS predicate,
        pg_get_indexdef(i.indexrelid)           AS defn,
        (
            SELECT array_agg(pg_get_indexdef(i.indexrelid, g.n, true) ORDER BY g.n)
            FROM generate_series(1, i.indnkeyatts) AS g(n)
        )                                       AS col_defs
    FROM pg_index i
    JOIN pg_class c      ON c.oid = i.indexrelid
    JOIN pg_class t      ON t.oid = i.indrelid
    JOIN pg_am am        ON am.oid = c.relam
    JOIN pg_namespace n  ON n.oid = c.relnamespace
    WHERE c.relname = :name
      AND n.nspname = :schema
    """
)

_COLUMN_INSPECT = sa.text(
    """
    SELECT column_name, data_type, character_maximum_length, is_nullable, column_default
    FROM information_schema.columns
    WHERE table_schema = :schema AND table_name = :table AND column_name IN :cols
    """
).bindparams(sa.bindparam("cols", expanding=True))


def _qual(table: str) -> str:
    return f'"{_SCHEMA}"."{table}"'


def _normalise_predicate(text: str | None) -> str:
    """``pg_get_expr`` renders ``(idempotency_key IS NOT NULL)``; compare without
    outer parentheses, case or whitespace differences."""
    value = " ".join((text or "").split()).lower()
    while value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    return value


def _inspect_index(bind) -> dict | None:
    row = bind.execute(_INDEX_INSPECT, {"name": _INDEX, "schema": _SCHEMA}).mappings().first()
    return dict(row) if row else None


def _index_matches(existing: dict) -> bool:
    """True iff the live index is exactly the unique partial btree we intend."""
    return (
        existing["table_name"] == _TABLE
        and existing["method"] == "btree"
        and bool(existing["is_unique"])
        and _normalise_predicate(existing["predicate"]) == _normalise_predicate(_PREDICATE)
        and list(existing["col_defs"] or []) == list(_INDEX_COLUMNS)
    )


def _inspect_columns(bind) -> dict[str, dict]:
    rows = bind.execute(
        _COLUMN_INSPECT,
        {"schema": _SCHEMA, "table": _TABLE, "cols": [name for name, _ in _COLUMNS]},
    ).mappings()
    return {row["column_name"]: dict(row) for row in rows}


def _column_matches(existing: dict, length: int) -> bool:
    return (
        existing["data_type"] == "character varying"
        and existing["character_maximum_length"] == length
        and existing["is_nullable"] == "YES"
        and existing["column_default"] is None
    )


def _assert_table(bind) -> None:
    """Refuse to run unless the target table (and the index's existing key columns)
    live in ``_SCHEMA`` — a non-default search_path must not relocate the work."""
    present = bind.execute(
        sa.text(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :table "
            "AND column_name IN ('organization_id', 'brand_id')"
        ),
        {"schema": _SCHEMA, "table": _TABLE},
    ).scalar()
    if present != 2:
        raise RuntimeError(
            f"0093 abort: {_SCHEMA}.{_TABLE} (with organization_id, brand_id) not found. "
            f"Refusing to run — check the connection's search_path / schema."
        )


def _acquire_lock(bind) -> None:
    """Session-level (survives the COMMIT inside autocommit_block); fails fast."""
    got = bind.execute(
        sa.text("SELECT pg_try_advisory_lock(:k)"), {"k": _ADVISORY_LOCK_KEY}
    ).scalar()
    if not got:
        raise RuntimeError(
            f"0093 abort: advisory lock {_ADVISORY_LOCK_KEY} is held by another migration "
            f"runner. Refusing to run 0093 concurrently."
        )


def _release_lock(bind) -> None:
    try:
        bind.execute(sa.text("SELECT pg_advisory_unlock(:k)"), {"k": _ADVISORY_LOCK_KEY})
    except Exception:
        pass  # the session ending releases it anyway


def _apply_session_guards(bind) -> None:
    bind.execute(sa.text("SELECT set_config('lock_timeout', :v, false)"), {"v": _LOCK_TIMEOUT})
    bind.execute(sa.text("SET statement_timeout = 0"))
    bind.execute(sa.text("SET idle_in_transaction_session_timeout = 0"))


def _reset_session_guards(bind) -> None:
    try:
        bind.execute(sa.text("RESET lock_timeout"))
        bind.execute(sa.text("RESET statement_timeout"))
        bind.execute(sa.text("RESET idle_in_transaction_session_timeout"))
    except Exception:
        pass


def _ensure_columns(bind) -> None:
    existing = _inspect_columns(bind)
    for name, length in _COLUMNS:
        current = existing.get(name)
        if current is None:
            op.add_column(_TABLE, sa.Column(name, sa.String(length), nullable=True), schema=_SCHEMA)
        elif not _column_matches(current, length):
            raise RuntimeError(
                f"0093 abort: column {_TABLE}.{name} already exists with a conflicting "
                f"definition ({current['data_type']}({current['character_maximum_length']}), "
                f"nullable={current['is_nullable']}, default={current['column_default']!r}) "
                f"and will NOT be altered."
            )


def upgrade() -> None:
    bind = op.get_bind()
    _acquire_lock(bind)
    try:
        _apply_session_guards(bind)
        _assert_table(bind)
        # Catalog-only (nullable, no default): no rewrite, existing rows untouched.
        _ensure_columns(bind)
        # CONCURRENTLY cannot run inside a transaction block. NOTE: this commits the
        # column additions above before the build starts (see module docstring).
        with op.get_context().autocommit_block():
            existing = _inspect_index(bind)
            if existing is not None:
                if not _index_matches(existing):
                    raise RuntimeError(
                        f"0093 abort: an index named {_INDEX!r} already exists with a "
                        f"conflicting definition and will NOT be altered: {existing['defn']!r}"
                    )
                if not (existing["is_valid"] and existing["is_ready"]):
                    # Our own leftover from an interrupted CONCURRENTLY build.
                    op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_SCHEMA}"."{_INDEX}"')
                    existing = None
            if existing is None:
                columns = ", ".join(f'"{c}"' for c in _INDEX_COLUMNS)
                op.execute(
                    f'CREATE UNIQUE INDEX CONCURRENTLY "{_INDEX}" ON {_qual(_TABLE)} '
                    f"({columns}) WHERE {_PREDICATE}"
                )
            built = _inspect_index(bind)
            if (
                built is None
                or not built["is_valid"]
                or not built["is_ready"]
                or not _index_matches(built)
            ):
                raise RuntimeError(
                    f"0093: index {_INDEX!r} is missing, invalid, not ready or not an exact "
                    f"match after the build. Re-run the migration to retry."
                )
    finally:
        _reset_session_guards(bind)
        _release_lock(bind)


def downgrade() -> None:
    bind = op.get_bind()
    _acquire_lock(bind)
    try:
        _apply_session_guards(bind)
        with op.get_context().autocommit_block():
            existing = _inspect_index(bind)
            # Ownership check: only drop the index this migration creates.
            if existing is not None and _index_matches(existing):
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_SCHEMA}"."{_INDEX}"')
        current = _inspect_columns(bind)
        for name, length in reversed(_COLUMNS):
            column = current.get(name)
            if column is None:
                continue  # already removed by an earlier, interrupted downgrade
            if not _column_matches(column, length):
                raise RuntimeError(
                    f"0093 downgrade abort: column {_TABLE}.{name} does not match the "
                    f"definition this migration created; refusing to drop it."
                )
            op.drop_column(_TABLE, name, schema=_SCHEMA)
    finally:
        _reset_session_guards(bind)
        _release_lock(bind)
