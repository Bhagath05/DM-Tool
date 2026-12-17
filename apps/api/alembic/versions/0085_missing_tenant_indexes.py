"""Create the 48 verified-missing tenant/attribute indexes (P0-4B Stage 2).

Revision ID: 0085_missing_tenant_indexes
Revises: 0084_generation_jobs
Create Date: 2026-12-03

Background
----------
P0-4B reconciled the SQLAlchemy ORM metadata to the DB at head (0084) using
per-model ``__table_args__`` declarations. After that reconciliation (and the
P0-4B.1 removal of 4 redundant brand_id declarations), ``compare_metadata``
reports exactly 48 ``add_index`` diffs: single-column btree indexes the ORM
declares (via ``TenantMixin`` ``index=True`` or a column ``index=True``) that
the physical database does not yet have. This migration creates those 48 — and
only those 48 — bringing ``add_index`` to 0.

Every index here is a **plain, non-unique, non-partial, single-column btree**
index. There are no expression columns, no DESC ordering, and no partial
predicates (those already exist in the DB as composite/partial indexes and are
NOT touched here).

Why CONCURRENTLY
----------------
On a populated production table a plain ``CREATE INDEX`` takes an
``ACCESS EXCLUSIVE`` lock that blocks writes for the duration of the build.
``CREATE INDEX CONCURRENTLY`` avoids that, at the cost of not being allowed to
run inside a transaction block — hence ``op.get_context().autocommit_block()``.

Idempotency, conflict safety, and crash recovery
-------------------------------------------------
``CREATE INDEX CONCURRENTLY`` is not transactional: a failed/interrupted build
leaves an *invalid* index behind, and because the surrounding Alembic version
bump is rolled back on error, a rerun re-executes this whole ``upgrade()``.
This migration therefore verifies each index against the PostgreSQL catalog
before acting, rather than relying on a blanket ``IF NOT EXISTS``:

* **Already present & healthy** (``indisvalid`` and ``indisready``, definition
  matches): skip — lets a rerun preserve completed work.
* **Invalid/not-ready leftover** whose definition matches the intended target:
  a partial build from an interrupted run — drop it CONCURRENTLY, then rebuild.
* **Same name, different definition**: abort loudly. We never silently adopt or
  overwrite an index we did not create.
* **Absent**: create it CONCURRENTLY, then verify it came out valid + ready.

Downgrade drops only the 48 by exact name, and only when the live definition
still matches what this migration creates (an ownership check), so a
coincidentally same-named unrelated index is never dropped.

P0-4E.2 production hardening
----------------------------
* **Schema qualification** (P2-1): the target schema is pinned to ``_SCHEMA``
  (``public``) instead of the implicit ``current_schema()``. ``upgrade()``
  refuses to run if any target table is absent from that schema, and every
  CREATE / DROP / catalog lookup is schema-qualified, so a non-default
  ``search_path`` can neither build indexes in the wrong schema nor mis-detect
  existing ones. (Alembic's own version table is governed by env.py's
  ``version_table_schema`` — unset here, so it resolves to ``public`` too;
  changing that is an env.py concern, out of this migration's scope.)
* **Single-runner guard** (P2-2): a *session-level* advisory lock
  (``_ADVISORY_LOCK_KEY``) is taken for the whole operation. Session scope is
  required because a transaction-scoped lock would be released by the COMMIT
  inside ``autocommit_block()``. A second concurrent runner fails fast instead
  of racing the catalog checks.
* **Timeout safeguards** (P2-3): ``lock_timeout`` bounds *lock acquisition*
  only; ``statement_timeout`` is deliberately disabled so a legitimately long
  CONCURRENTLY build is never killed mid-flight (which would just create an
  invalid index and churn). ``idle_in_transaction_session_timeout`` is disabled
  so the migration session is not reaped. All three are session-scoped and
  RESET in a ``finally``.

Recovery runbook (P2-4 — recovery is RE-RUN UPGRADE, not downgrade)
-------------------------------------------------------------------
``alembic downgrade`` is NOT the recovery path for a partially completed
upgrade: if ``upgrade()`` aborts, the version stays at 0084 (0085 is "not
applied"), so downgrade would be a no-op while committed indexes linger. The
recovery path for a partial upgrade is always to **re-run ``alembic upgrade``**,
which skips healthy indexes and finishes the rest.

* **A. Interrupted before any index** — version still 0084; nothing created (or
  only invalid leftovers). Action: re-run upgrade.
* **B. Interrupted after some indexes are valid** — version still 0084; the
  valid ones are detected and skipped on rerun. Action: re-run upgrade.
* **C. Interrupted with an invalid leftover** — the matching-definition invalid
  index is dropped CONCURRENTLY and rebuilt on rerun. Action: re-run upgrade.
* **D. Upgrade completed but the app deploy later fails** — the indexes are
  additive and harmless to the old code; leave them, or run
  ``alembic downgrade -1`` deliberately to remove exactly these 48.
* **E. Downgrade interrupted partway** — version still 0085; already-dropped
  indexes are skipped and the rest removed on a downgrade rerun (idempotent).
* **F. Same-name conflicting index detected** — upgrade aborts without touching
  it; an operator must inspect and resolve the foreign index, then re-run.

Verify recovery with::

    SELECT c.relname, i.indisvalid, i.indisready
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname LIKE 'ix_%';

Any ``indisvalid = false`` row is an invalid leftover a rerun will rebuild.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0085_missing_tenant_indexes"
down_revision: str | None = "0084_generation_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# --- P0-4E.2 hardening knobs -------------------------------------------------
# Canonical application schema that holds every tenant table. All CREATE / DROP
# / catalog lookups are qualified with it, and upgrade() refuses to run if the
# target tables are not here — so a non-default search_path cannot relocate or
# hide the work. Change only alongside env.py's version_table_schema.
_SCHEMA = "public"
# Stable session-level advisory-lock key (bigint). Every runner of THIS
# migration contends on it, so two concurrent `alembic upgrade`s cannot race.
# Arbitrary but fixed; documented here is the only source of truth.
_ADVISORY_LOCK_KEY = 408_500_085
# Bounds ONLY the wait to acquire CONCURRENTLY's locks — not the build itself.
# On timeout the statement errors and the migration aborts cleanly (version not
# advanced); a later rerun recovers. Operators may raise it for busy tables.
_LOCK_TIMEOUT = "5s"


# (index_name, table, (column, ...)) — the 48 verified-missing indexes.
# Columns are exact and ordered; every entry is non-unique, non-partial,
# single-column btree. Generated from compare_metadata(DB@0084, ORM); do not
# hand-edit without re-running the comparison.
_INDEXES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # ---- advisor_agent_reports ----
    ("ix_advisor_agent_reports_report_type", "advisor_agent_reports", ("report_type",)),
    # ---- advisor_outcomes ----
    ("ix_advisor_outcomes_evaluation_status", "advisor_outcomes", ("evaluation_status",)),
    # ---- advisor_recommendations ----
    ("ix_advisor_recommendations_record_type", "advisor_recommendations", ("record_type",)),
    (
        "ix_advisor_recommendations_source_fingerprint",
        "advisor_recommendations",
        ("source_fingerprint",),
    ),
    ("ix_advisor_recommendations_status", "advisor_recommendations", ("status",)),
    ("ix_advisor_recommendations_user_id", "advisor_recommendations", ("user_id",)),
    # ---- agent_action_approvals ----
    ("ix_agent_action_approvals_status", "agent_action_approvals", ("status",)),
    # ---- belief_evidence ----
    ("ix_belief_evidence_brand_id", "belief_evidence", ("brand_id",)),
    # ---- brain_icp_evidence ----
    ("ix_brain_icp_evidence_organization_id", "brain_icp_evidence", ("organization_id",)),
    # ---- connector_metrics ----
    ("ix_connector_metrics_provider_slug", "connector_metrics", ("provider_slug",)),
    # ---- content_assets ----
    ("ix_content_assets_asset_type", "content_assets", ("asset_type",)),
    ("ix_content_assets_source_id", "content_assets", ("source_id",)),
    ("ix_content_assets_status", "content_assets", ("status",)),
    ("ix_content_assets_user_id", "content_assets", ("user_id",)),
    # ---- content_comments ----
    ("ix_content_comments_brand_id", "content_comments", ("brand_id",)),
    ("ix_content_comments_organization_id", "content_comments", ("organization_id",)),
    # ---- content_folders ----
    ("ix_content_folders_organization_id", "content_folders", ("organization_id",)),
    # ---- content_review_events ----
    ("ix_content_review_events_brand_id", "content_review_events", ("brand_id",)),
    ("ix_content_review_events_organization_id", "content_review_events", ("organization_id",)),
    # ---- content_versions ----
    ("ix_content_versions_organization_id", "content_versions", ("organization_id",)),
    # ---- creative_generation_job ----
    ("ix_creative_generation_job_organization_id", "creative_generation_job", ("organization_id",)),
    # ---- crm_activities ----
    ("ix_crm_activities_organization_id", "crm_activities", ("organization_id",)),
    # ---- crm_ai_insights ----
    ("ix_crm_ai_insights_organization_id", "crm_ai_insights", ("organization_id",)),
    # ---- crm_companies ----
    ("ix_crm_companies_organization_id", "crm_companies", ("organization_id",)),
    # ---- crm_contacts ----
    ("ix_crm_contacts_organization_id", "crm_contacts", ("organization_id",)),
    # ---- crm_deal_contacts ----
    ("ix_crm_deal_contacts_brand_id", "crm_deal_contacts", ("brand_id",)),
    ("ix_crm_deal_contacts_organization_id", "crm_deal_contacts", ("organization_id",)),
    # ---- crm_deal_stage_events ----
    ("ix_crm_deal_stage_events_brand_id", "crm_deal_stage_events", ("brand_id",)),
    ("ix_crm_deal_stage_events_organization_id", "crm_deal_stage_events", ("organization_id",)),
    # ---- crm_deals ----
    ("ix_crm_deals_organization_id", "crm_deals", ("organization_id",)),
    # ---- crm_email_enrollments ----
    ("ix_crm_email_enrollments_organization_id", "crm_email_enrollments", ("organization_id",)),
    # ---- crm_email_folders ----
    ("ix_crm_email_folders_organization_id", "crm_email_folders", ("organization_id",)),
    # ---- crm_email_sequence_steps ----
    ("ix_crm_email_sequence_steps_brand_id", "crm_email_sequence_steps", ("brand_id",)),
    (
        "ix_crm_email_sequence_steps_organization_id",
        "crm_email_sequence_steps",
        ("organization_id",),
    ),
    # ---- crm_email_sequences ----
    ("ix_crm_email_sequences_name", "crm_email_sequences", ("name",)),
    ("ix_crm_email_sequences_organization_id", "crm_email_sequences", ("organization_id",)),
    # ---- crm_email_template_versions ----
    ("ix_crm_email_template_versions_brand_id", "crm_email_template_versions", ("brand_id",)),
    (
        "ix_crm_email_template_versions_organization_id",
        "crm_email_template_versions",
        ("organization_id",),
    ),
    # ---- crm_email_templates ----
    ("ix_crm_email_templates_organization_id", "crm_email_templates", ("organization_id",)),
    # ---- crm_emails ----
    ("ix_crm_emails_organization_id", "crm_emails", ("organization_id",)),
    # ---- crm_pipeline_stages ----
    ("ix_crm_pipeline_stages_organization_id", "crm_pipeline_stages", ("organization_id",)),
    # ---- crm_pipelines ----
    ("ix_crm_pipelines_organization_id", "crm_pipelines", ("organization_id",)),
    # ---- crm_tasks ----
    ("ix_crm_tasks_organization_id", "crm_tasks", ("organization_id",)),
    # ---- performance_events ----
    ("ix_performance_events_upload_id", "performance_events", ("upload_id",)),
    # ---- scheduled_posts ----
    ("ix_scheduled_posts_platform", "scheduled_posts", ("platform",)),
    ("ix_scheduled_posts_scheduled_at", "scheduled_posts", ("scheduled_at",)),
    ("ix_scheduled_posts_user_id", "scheduled_posts", ("user_id",)),
    # ---- website_discoveries ----
    ("ix_website_discoveries_organization_id", "website_discoveries", ("organization_id",)),
)


_INSPECT = sa.text(
    """
    SELECT
        t.relname                       AS table_name,
        am.amname                       AS method,
        i.indisunique                   AS is_unique,
        i.indisvalid                    AS is_valid,
        i.indisready                    AS is_ready,
        (i.indpred IS NOT NULL)         AS is_partial,
        pg_get_indexdef(i.indexrelid)   AS defn,
        (
            SELECT array_agg(pg_get_indexdef(i.indexrelid, g.n, true) ORDER BY g.n)
            FROM generate_series(1, i.indnkeyatts) AS g(n)
        )                               AS col_defs
    FROM pg_index i
    JOIN pg_class c      ON c.oid = i.indexrelid
    JOIN pg_class t      ON t.oid = i.indrelid
    JOIN pg_am am        ON am.oid = c.relam
    JOIN pg_namespace n  ON n.oid = c.relnamespace
    WHERE c.relname = :name
      AND n.nspname = :schema
    """
)


def _inspect(bind, name: str) -> dict | None:
    """Return a dict describing index ``name`` in schema ``_SCHEMA``, else None."""
    row = bind.execute(_INSPECT, {"name": name, "schema": _SCHEMA}).mappings().first()
    return dict(row) if row else None


def _matches(existing: dict, table: str, cols: tuple[str, ...]) -> bool:
    """True iff the live index is structurally the plain btree index we intend:
    same table, btree, non-unique, non-partial, exact ordered key columns."""
    return (
        existing["table_name"] == table
        and existing["method"] == "btree"
        and not existing["is_unique"]
        and not existing["is_partial"]
        and list(existing["col_defs"] or []) == list(cols)
    )


def _col_list(cols: tuple[str, ...]) -> str:
    return ", ".join(f'"{c}"' for c in cols)


def _qual(table: str) -> str:
    """Schema-qualify + quote a table name (``"public"."table"``)."""
    return f'"{_SCHEMA}"."{table}"'


def _assert_schema(bind) -> None:
    """Refuse to run unless every target table lives in ``_SCHEMA``.

    Guards against a non-default ``search_path`` silently relocating the work:
    without this, ``CREATE INDEX ... ON "table"`` could resolve the table in a
    different schema (or fail) while the catalog check looked elsewhere.
    """
    tables = sorted({t for _, t, _ in _INDEXES})
    stmt = sa.text(
        "SELECT c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r', 'p') AND n.nspname = :schema "
        "AND c.relname IN :tables"
    ).bindparams(sa.bindparam("tables", expanding=True))
    present = set(bind.execute(stmt, {"schema": _SCHEMA, "tables": tables}).scalars().all())
    missing = sorted(set(tables) - present)
    if missing:
        raise RuntimeError(
            f"0085 abort: target tables missing from schema {_SCHEMA!r}: {missing}. "
            f"Refusing to run — check the connection's search_path / schema."
        )


def _acquire_lock(bind) -> None:
    """Take a session-level advisory lock so only one runner executes 0085.

    Session scope (``pg_try_advisory_lock``, not ``_xact_``) is mandatory: the
    COMMIT inside ``autocommit_block()`` would release a transaction-scoped
    lock. Fails fast rather than blocking, so a second runner is rejected.
    """
    got = bind.execute(
        sa.text("SELECT pg_try_advisory_lock(:k)"), {"k": _ADVISORY_LOCK_KEY}
    ).scalar()
    if not got:
        raise RuntimeError(
            f"0085 abort: advisory lock {_ADVISORY_LOCK_KEY} is held by another "
            f"migration runner. Refusing to run 0085 concurrently."
        )


def _release_lock(bind) -> None:
    """Best-effort release. If the connection is already gone the session ends
    and PostgreSQL drops the lock automatically, so a failure here is benign."""
    try:
        bind.execute(sa.text("SELECT pg_advisory_unlock(:k)"), {"k": _ADVISORY_LOCK_KEY})
    except Exception:
        pass


def _apply_session_guards(bind) -> None:
    """Session-scoped (NOT ``LOCAL``, so they survive ``autocommit_block``
    commits). ``statement_timeout`` is disabled on purpose: killing a long
    CONCURRENTLY build mid-flight only yields an invalid index and churn —
    recovery, not a timeout, is the safety mechanism. ``lock_timeout`` bounds
    only lock acquisition."""
    # Parameterized set_config (session-level, is_local=false) is equivalent to
    # ``SET lock_timeout = '<value>'`` but binds the value instead of
    # interpolating it into the SQL text (no injection surface; the value is a
    # trusted constant regardless).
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


def upgrade() -> None:
    bind = op.get_bind()
    _acquire_lock(bind)  # single-runner guard (session-level; survives autocommit)
    try:
        _apply_session_guards(bind)  # lock_timeout + disabled statement/idle timeouts
        _assert_schema(bind)  # refuse to operate outside the expected schema
        # CONCURRENTLY cannot run inside a transaction block.
        with op.get_context().autocommit_block():
            for name, table, cols in _INDEXES:
                existing = _inspect(bind, name)
                if existing is not None:
                    if not _matches(existing, table, cols):
                        raise RuntimeError(
                            f"0085 abort: an index named {name!r} already exists with a "
                            f"conflicting definition and will NOT be altered: "
                            f"{existing['defn']!r}"
                        )
                    if existing["is_valid"] and existing["is_ready"]:
                        # Completed on an earlier run (or already present) — skip so
                        # a rerun preserves finished work.
                        continue
                    # Matches the intended target but is invalid/not-ready: a leftover
                    # from an interrupted CONCURRENTLY build. Safe to drop + rebuild.
                    op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_SCHEMA}"."{name}"')

                op.execute(
                    f'CREATE INDEX CONCURRENTLY "{name}" ON {_qual(table)} ({_col_list(cols)})'
                )

                built = _inspect(bind, name)
                if built is None or not built["is_valid"] or not built["is_ready"]:
                    raise RuntimeError(
                        f"0085: index {name!r} did not build cleanly "
                        f"(missing / indisvalid=false / indisready=false). "
                        f"Re-run the migration to retry; completed indexes are preserved."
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
            for name, table, cols in _INDEXES:
                existing = _inspect(bind, name)
                if existing is None:
                    continue
                # Ownership check: only drop an index that still matches what this
                # migration creates — never a coincidentally same-named foreign one.
                if not _matches(existing, table, cols):
                    continue
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_SCHEMA}"."{name}"')
    finally:
        _reset_session_guards(bind)
        _release_lock(bind)
