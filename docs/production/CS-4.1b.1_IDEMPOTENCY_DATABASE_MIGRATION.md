# CS-4.1b.1 — Additive Database Migration for Server-Side Idempotency

| Field | Value |
|---|---|
| Milestone | CS-4.1b.1 — migration only (local; **not committed, not pushed, not deployed**) |
| Branch / HEAD | `feature/creative-studio-cs3-image-mvp` @ `5ad01395449441c9129ed2ab56a8a9a141ed53c1` (unchanged) |
| Migration revision | `0093_creative_job_idempotency` (29 characters; within the 32-character `alembic_version.version_num` limit documented in 0089) |
| Parent revision | `0092_notification_delivery` — the single head, verified with `alembic heads` before editing |
| Design | `docs/production/CS-4.1b.0_SERVER_SIDE_IDEMPOTENCY_DESIGN.md` (approved Option A) |
| Production migration | **None.** Every migration ran only against disposable local PostgreSQL 17.11 databases, now destroyed |
| Paid API calls | **None** |

## 1. Files changed

| File | Change |
|---|---|
| `apps/api/alembic/versions/0093_creative_job_idempotency.py` | **New** migration. |
| `apps/api/aicmo/modules/creative/gateway/models.py` | **Declaration only:** the two columns and the index added to the ORM model. |
| `apps/api/tests/creative/test_gateway_idempotency_index_pg.py` | **New** Postgres-only tests (17) pinning the database guarantees. |
| `docs/production/CS-4.1b.1_IDEMPOTENCY_DATABASE_MIGRATION.md` | This report. |

**Disclosure — the ORM change.** The milestone forbids application-code changes, but it also
requires `alembic check` to report no drift. Those two requirements conflict: unless the ORM
declares the new columns and index, `alembic check` reports them as drift. The approved CS-4.1b.0
design already places "ORM columns/index + parity test" inside CS-4.1b.1 (§5.3, §15), so the model
now *declares* them. No code reads or writes either column, no service, router, schema or
frontend file changed, and the full backend suite is green (§7). If you prefer, the declaration
can be split into its own commit.

**Deviation from the design document:**

* `request_fingerprint` is `VARCHAR(128)`, not the 80 sketched in CS-4.1b.0. 128 follows the
  repository convention for versioned fingerprints (`advisor_recommendations.source_fingerprint
  String(128)`; `provider_operations.idempotency_key String(128)`). It holds `v1:` plus 64 hex
  characters (67) with room for an algorithm label.
* `idempotency_key` is `VARCHAR(100)`, identical to `generation_jobs.idempotency_key`.

## 2. Schema changes

```sql
ALTER TABLE public.creative_generation_job ADD COLUMN idempotency_key     VARCHAR(100);  -- NULL, no default
ALTER TABLE public.creative_generation_job ADD COLUMN request_fingerprint VARCHAR(128);  -- NULL, no default
```

* Both are nullable with no default, so each `ADD COLUMN` is a **catalog-only** change. Verified:
  the table's `relfilenode` is identical before and after the upgrade, so there was no rewrite.
* Existing rows are untouched; both columns read as NULL.
* Keyless (pre-CS-4.1b) requests remain valid: NULL keys fall outside the partial index.
* `request_fingerprint` is intended for a versioned one-way SHA-256 (`v1:<hex>`), never raw
  prompt text. *No CHECK constraint enforces the format yet.* That is deliberately left to
  CS-4.1b.2, where the format is finalised, to avoid locking it in prematurely.

## 3. Exact index definition

The migration executes:

```sql
CREATE UNIQUE INDEX CONCURRENTLY "uq_creative_generation_job_idem"
    ON "public"."creative_generation_job" ("organization_id", "brand_id", "idempotency_key")
    WHERE idempotency_key IS NOT NULL;
```

| Catalog property (verified with `pg_index` after the build) | Value |
|---|---|
| unique / valid / ready | true / true / true |
| access method | btree |
| key columns (in order) | `organization_id`, `brand_id`, `idempotency_key` |
| predicate (`pg_get_expr`) | `(idempotency_key IS NOT NULL)` — **no `status` term** |

The predicate deliberately has no status condition. A key bound to a `running`, `recovering`,
`succeeded`, `partial`, `failed` or `outcome_unknown` job can never be inserted again; this is
tested for every state, plus a running → succeeded transition. It differs on purpose from
`uq_generation_jobs_active_idem` (0084), which covers active jobs only.

The ORM mirror in `models.py` declares:

```python
Index("uq_creative_generation_job_idem", "organization_id", "brand_id", "idempotency_key",
      unique=True, postgresql_where=text("idempotency_key IS NOT NULL"))
```

## 4. Concurrent-index strategy (follows the hardened 0085 pattern)

**Transaction handling:**

* `apps/api/alembic/env.py` runs the whole upgrade inside **one** `context.begin_transaction()`.
* `CREATE INDEX CONCURRENTLY` cannot run in a transaction, so it runs inside
  `op.get_context().autocommit_block()`. That block **commits everything before it**, including
  0093's own `ADD COLUMN`s.
* If the build then fails, the columns stay committed while `alembic_version` stays at 0092, so a
  rerun re-executes the whole `upgrade()`. Every step therefore checks the catalog before acting.

**Columns:**

| Catalog state | Action |
|---|---|
| Absent | Add |
| Present as `varchar(n)`, nullable, no default (left by an interrupted run) | Keep |
| Present with anything else | Abort loudly; never altered |

**Index:**

| Catalog state | Action |
|---|---|
| Valid and ready and an exact match (table, btree, unique, columns, predicate) | Keep |
| Exact match but invalid or not ready (an interrupted CONCURRENTLY build) | `DROP INDEX CONCURRENTLY`, then rebuild |
| Same name, different definition | Abort loudly; never adopted or overwritten |
| Absent | Build CONCURRENTLY |

**Post-build verification.** The index is re-read and must be valid, ready and an exact match.
Otherwise the migration raises, so a missing or invalid index is never silently accepted.

**Guards:**

* A session-level advisory lock (`408_500_093`) rejects a second concurrent runner. It is
  session-level because the commit inside `autocommit_block` would release a transaction-level
  lock.
* `lock_timeout = 5s` means `ADD COLUMN` (which needs a brief ACCESS EXCLUSIVE lock) gives up
  instead of queueing production traffic behind a long transaction.
* `statement_timeout` and `idle_in_transaction_session_timeout` are disabled for the session and
  reset in `finally`.

**Schema qualification:** every statement uses `"public"`, and the migration refuses to run if
the table and its `organization_id` / `brand_id` columns aren't found there.

**Limitation (same as 0085):** catalog inspection needs a live connection, so offline
`alembic upgrade --sql` is not supported for 0093.

## 5. Upgrade and downgrade behaviour

* **Upgrade:**
  1. Acquire the lock and apply the guards.
  2. Assert the schema.
  3. Ensure the columns (transactional).
  4. Inside the autocommit block, inspect and build the index, then verify it.
  5. Release the lock.
* **Downgrade:**
  1. Acquire the lock and apply the guards.
  2. Drop the index CONCURRENTLY — only if it is the exact index 0093 creates (ownership check).
  3. Drop the two columns — only if they match what 0093 created; columns already removed by an
     interrupted downgrade are skipped, so a rerun is safe.
* **WARNING:** downgrading after keyed requests have been accepted **discards stored keys and
  fingerprints and removes the database-enforced duplicate protection**. Later retries of those
  keys would be treated as new, paid generations. Use it only as a deliberate, reviewed rollback,
  never casually in production.
* **Recovery path for a partial upgrade is re-running `alembic upgrade`, not downgrading.** The
  version is not advanced until everything has been verified.

## 6. Existing data preservation (verified)

The lifecycle script seeded `succeeded`, `failed` and `recovering` jobs with JSONB `results` and
`params`, then hashed each row with the new columns excluded (`md5(to_jsonb(row) - new columns)`):

* Row hashes are **identical** after upgrade, after downgrade, and at the end of all 11 phases.
* All existing rows have `idempotency_key` and `request_fingerprint` = NULL.
* `relfilenode` is unchanged, so no table rewrite occurred.

## 7. Test results (all fresh, local, disposable PostgreSQL 17.11)

### 7.1 Migration lifecycle — 28/28 checks passed

The script runs against a dedicated throwaway database. It lives in the scratchpad and is **not
committed**, because it downgrades, stamps and deliberately corrupts state. It was re-run after
the final formatting pass; the final migration file's sha256 begins `bc581341`.

| # | Requirement | Result |
|---|---|---|
| 1 | Upgrade from the actual parent `0092_notification_delivery` | PASS |
| 2 | Existing rows unchanged (hash-identical, no rewrite) | PASS |
| 3 | Existing NULL-key rows allowed | PASS |
| 11 | Downgrade on a disposable DB (columns and index removed, rows unchanged, version 0092) | PASS |
| 12 | Re-upgrade after downgrade | PASS |
| 13 | `alembic check` → "No new upgrade operations detected." | PASS |
| — | Rerun over completed work (stamp 0092 → upgrade) skips the healthy column and index; still exactly one index | PASS |
| — | **Interrupted build:** duplicate keyed rows make the CONCURRENTLY build fail → not recorded as applied (0092), invalid index left and detected → after the duplicates were resolved, the rerun dropped the leftover and rebuilt a valid index, keeping the existing columns | PASS |
| — | Same-name index with a different definition → upgrade aborts and the foreign index is untouched → succeeds once resolved | PASS |
| — | Conflicting pre-existing column type → upgrade aborts, no index created | PASS |
| — | Second concurrent runner (advisory lock held) → rejected fast | PASS |
| — | A long transaction holding a table lock → `ADD COLUMN` fails on `lock_timeout` and nothing is half-applied | PASS |

### 7.2 Database guarantees — `tests/creative/test_gateway_idempotency_index_pg.py`: 17 passed (×3 runs)

| # | Requirement | Test |
|---|---|---|
| 3 | NULL keys unrestricted | `test_null_keys_are_unrestricted` |
| 4 | Unique keys accepted | `test_distinct_keys_are_accepted` |
| 5 | Duplicate org/brand/key rejected (`IntegrityError` naming the index) | `test_duplicate_org_brand_key_is_rejected` |
| 6 | Same key in another organization allowed | `test_same_key_in_another_organization_is_allowed` |
| 7 | Same key in another brand of the same org allowed | `test_same_key_in_another_brand_of_the_same_org_is_allowed` |
| 8, 9 | Completed, failed, unknown (and running, recovering, partial) covered | `test_every_lifecycle_state_keeps_the_key_bound[×6]`, `test_completing_a_job_does_not_release_its_key` |
| 10 | Concurrent inserts cannot create duplicates | `test_concurrent_inserts_cannot_create_two_rows[commit, rollback]` (see below) |
| — | Catalog: unique, valid, ready, btree, ordered columns, status-free predicate; column types | `test_index_catalog_…`, `test_columns_…` |
| — | ORM declaration matches the migration | `test_orm_declares_the_same_index` |

**How the concurrency test works:**

1. A holder session inserts key K without committing.
2. Four competitors are started: two plain `INSERT`s and two `INSERT … ON CONFLICT DO NOTHING
   RETURNING`.
3. The test asserts all four are **blocked inside Postgres**.
4. **Holder commits:** both plain inserts raise a unique violation, both upserts return no row,
   and there is exactly one row.
5. **Holder rolls back:** exactly **one** competitor wins and the rest lose cleanly. There is
   exactly one row and no orphan.

**Mutation checks — the tests catch a broken index:**

* Index dropped: **11 failed**. Every uniqueness, lifecycle, concurrency and catalog test went
  red. The 6 that passed are the ones that must pass without the index: NULL keys, distinct keys,
  cross-org, cross-brand, column shape and ORM parity.
* Index replaced by an **active-only** variant (`WHERE status IN ('running','recovering') AND …`):
  **8 failed**, including every terminal-state test. The migration rerun also **refused to adopt**
  that index ("already exists with a conflicting definition").
* Both mutants were restored through the migration's own rerun path, back to 17/17 and no drift.

### 7.3 Regression

| Run | Result |
|---|---|
| Fresh DB built from empty to head 0093 in one `alembic upgrade head` (so 0085's and 0093's autocommit blocks both ran) | `0093_creative_job_idempotency (head)` |
| `alembic check` | "No new upgrade operations detected." |
| Gateway suites (CS-4.1a + CS-1/CS-3 + new) | 71 passed |
| `tests/db` + `tests/rls` | 20 passed |
| Full backend suite (rebuilt DB, final files) | **2953 passed, 0 failed, 85 skipped** (= 2936 before + 17 new; skips are Redis-gated, the opt-in paid-provider smoke test (correctly not run) and a Docker-only test) |
| `ruff check` (3 changed files) | clean (`models.py` was also clean at HEAD) |
| `ruff format` | new migration and new test formatted. `models.py` left as-is: its only formatter diff is a pre-existing line, and the file was not formatted at HEAD |
| `pyright` (3 changed files) | 0 errors |

### 7.4 PostgreSQL versions

* **Tested:** PostgreSQL **17.11** (Homebrew), the only local server available.
* **PostgreSQL 16: PENDING — not verified anywhere yet.** CI uses `postgres:16`
  (`.github/workflows/security.yml`), but:
  * CI's `alembic upgrade head` step would apply 0093 on PG 16. That is the only PG 16 coverage
    CI gives today.
  * CI's backend pytest selection (`tests/db/test_model_registration_complete.py`,
    `tests/tenancy`, `tests/business_dna`, `tests/generation`, `tests/queue`, `tests/security`)
    does **not** include `tests/creative`. The new index tests would therefore **not** run on
    PG 16 in CI as currently configured.
  * The workflow triggers only on push/PR to `main`/`develop`, so it has not run for this branch.
  * Closing the gap needs either a PG 16 run of `test_gateway_idempotency_index_pg.py` and the
    lifecycle script, or adding the test file to the CI selection (a workflow change, not made
    here). Installing PG 16 locally was outside this milestone's permissions.
* **Production:** the version is not pinned in `render.yaml` **[NEEDS-VERIFY]**. Every feature
  used (partial unique index, `ON CONFLICT … WHERE`, CONCURRENTLY, `pg_get_expr`,
  `indnkeyatts`, advisory locks) exists in PG ≥ 11. `NULLS NOT DISTINCT` (PG 15+) is not used.

### 7.5 Commit-time re-verification (fresh, before the local commit)

All of these were re-run on a **new** disposable PostgreSQL 17.11 cluster, since destroyed,
against the exact files committed:

* Migration file sha256: `bc5813417be6…24f6`.
* Lifecycle script: **28/28**.
* From-empty `alembic upgrade head` → `0093_creative_job_idempotency (head)`.
* `alembic check`: no drift.
* New index tests: **17 passed**.
* Gateway suites: **71 passed**.
* CI's own backend pytest selection, run locally: 195 passed, 84 skipped (Redis-gated).
* Full backend suite: **2953 passed, 0 failed, 85 skipped**.
* `ruff` clean; `pyright` 0 errors.

The upgrade/downgrade/re-upgrade evidence comes from the scratchpad lifecycle script, **not**
from the committed test file.

## 8. Failure and recovery behaviour (operator runbook)

| Situation | State left behind | Action |
|---|---|---|
| Lock timeout before or at `ADD COLUMN` | nothing (transaction rolled back), version 0092 | re-run when the blocking transaction ends |
| Second runner while one is active | nothing, version 0092 | let the first finish |
| Index build interrupted or failed | columns committed (harmless, NULL); possibly an **invalid** index; version 0092 | re-run `alembic upgrade`: keeps the columns, drops and rebuilds the index |
| Build fails on a uniqueness violation | as above; the error names the index | impossible on a fresh deploy (nothing writes keys yet); otherwise resolve the duplicate keyed rows, then re-run |
| Foreign same-name index or conflicting column | untouched; version 0092 | operator inspects and resolves, then re-runs |
| Need to roll back after keyed traffic | — | deliberate, reviewed `alembic downgrade -1`; protection and stored keys are lost (§5) |

Inspect the index with:

```sql
SELECT c.relname, i.indisvalid, i.indisready, pg_get_indexdef(i.indexrelid)
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
WHERE c.relname = 'uq_creative_generation_job_idem';
```

## 9. Production deployment implications

1. **Auto-applied on deploy.** `apps/api/start.sh` runs `alembic upgrade head` on every API boot
   (Render `startCommand: bash start.sh`). Merging this to `main` applies 0093 at the next API
   deploy, together with the still-held 0084–0092 chain (P0-7.5.1 HOLD). It must ship only under
   an approved deploy plan.
2. **Order: migration before code.**
   * Because the ORM now declares the columns, any process running this code against an
     **un-migrated** database fails when it loads gateway jobs (`column … does not exist`).
   * The API is safe: `start.sh` migrates before `uvicorn` starts.
   * The ARQ **worker** (`uv run arq …`) does **not** run migrations. If it starts with the new
     code before the API has migrated, its per-minute gateway recovery sweep fails until the
     migration lands. The sweep is best-effort and only logs `gateway.recovery.sweep_failed`.
   * Recommended deploy order: API (migration) first, then the worker.
3. **Lock impact.**
   * `ADD COLUMN` takes a brief ACCESS EXCLUSIVE lock, bounded by `lock_timeout = 5s`.
   * The index is built CONCURRENTLY, so writes are not blocked. The table is low-volume and
     every existing row has a NULL key, so the build is fast.
4. **Old code against the new schema is safe.** The old ORM simply ignores the extra nullable
   columns, so an application rollback without a schema rollback works.
5. **The key is not required yet.** No API or frontend behaviour changed; keyless requests behave
   exactly as before.

## 10. Remaining implementation dependencies (not started)

| Step | Scope |
|---|---|
| CS-4.1b.2 | Idempotency module: key parsing and validation (`Idempotency-Key` preferred, `X-Idempotency-Key` compatible, differing values → 400), canonical v1 fingerprint, replay classification. Decide whether to add a CHECK constraint for the fingerprint format. |
| CS-4.1b.3 | Service and router: T0 `INSERT … ON CONFLICT (organization_id, brand_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING`. Responses: 201 owner; 202 while processing; 200 for completed, unknown or recovering; 409 for a fingerprint or user mismatch. Persist `params["request"]`. No automatic key expiry. |
| CS-4.1b.4 | Frontend key lifecycle, transport retry, polling, replay and 409 UX. |
| CS-4.1b.5–7 | API-level concurrency and recovery tests, PG 16 verification (still pending — see §7.4; requires adding the test file to the CI selection or a PG 16 run), full regression, report. |

Still separate: CS-4.2 (provider-call ledger), CS-4.3 (rate limit and quota — the gateway POST
is still outside the `"gen"` rate-limit scope), CS-4.4 (background generation) and CS-7
(job-table unification).
