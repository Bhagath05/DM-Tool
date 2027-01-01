# CS-4.3.2 — Financial Reservation Schema (Migration 0094)

| | |
|---|---|
| Branch / base | `feature/creative-studio-cs3-image-mvp` @ `c63116d7cd29f29142f421db4e683f6691457207` |
| New revision | `0094_quota_reservation_gateway` (down: `0093_creative_job_idempotency`) |
| Status | Implemented and verified locally on PostgreSQL 16.16 and 17.11. Committed locally together with CS-4.3.3 in `feat(creative-studio): add atomic financial reservations`. **Not pushed, not CI-verified, not deployed, not applied to any persistent or production database.** |

> **Scope note (added when CS-4.3.2 and CS-4.3.3 were committed together).** This report describes the schema milestone as it stood **before** CS-4.3.3. Its "not implemented", "no code creates them yet" and "still to decide" statements (this box, §9, §14 and §15) record that state. The lifecycle, daily cap, fail-closed org-budget guard and gateway reconciliation are now implemented and documented in [`CS-4.3.3_ATOMIC_FINANCIAL_RESERVATION_LIFECYCLE.md`](CS-4.3.3_ATOMIC_FINANCIAL_RESERVATION_LIFECYCLE.md). There, §15's open decisions were settled as **per organization + user, per UTC calendar day**. Reconciliation was built as a **separate gateway sweep** rather than a branch inside the legacy `reconcile_reservations`, so legacy behaviour is unchanged. Provider cost accounting (CS-4.4) and the other image paths (CS-4.3.6) are still not implemented.

> **Schema only. Nothing below is implemented yet:**
> - **No quota reservation lifecycle.** No code path creates, settles, releases or reconciles a gateway reservation; that is CS-4.3.3.
> - **No daily image cap enforcement.**
> - **No organization spend ceiling.**
> - **No provider cost accounting.**
> - **Other direct image-generation paths remain unsecured** (Design AI-edit and campaign builder, `generate_image_asset`; CS-4.3.6).
>
> Creative Gateway runtime behaviour is unchanged.

## 1. Original schema limitation

`quota_reservation` (migration 0088) is the platform's only reservation table:
- **Its owning job is mandatory:** `generation_job_id UUID **NOT NULL** REFERENCES generation_jobs(id) ON DELETE CASCADE`, with `UNIQUE (generation_job_id)`.
- **Gateway jobs can't fit:** they live in `creative_generation_job`, so they could not own a reservation without creating a duplicate job row in the legacy table.
- **No user:** there is no user column, so a per-user daily limit could not be expressed.

## 2. Phase 0 findings (repository-verified)

| # | Question | Finding |
|---|---|---|
| 1 | Table structure | `organization_id` (NOT NULL, FK organizations CASCADE), `brand_id` (NULL, FK brands SET NULL), `generation_job_id` (NOT NULL, FK generation_jobs CASCADE), `usage_kind` varchar(32), `quantity` int, `period_start` / `period_end`, `state`, `reconcile_reason`, timestamps |
| 2 | FKs and constraints | 3 FKs (default-named). CHECKs: `ck_quota_reservation_qty_positive`, `_period_valid`, `_state_valid`. `uq_quota_reservation_job` |
| 3 | Unique indexes | `uq_quota_reservation_job (generation_job_id)` |
| 4 | Lookup indexes | `ix_quota_reservation_org_kind_period_state (organization_id, usage_kind, period_start, state)`, the monthly capacity aggregate |
| 5 | Code assuming NOT NULL | **None.** `reserve_and_create_job` always sets it; `settle_reservation` filters by value; `reconcile_reservations` uses an INNER JOIN to `generation_jobs`, so rows without a legacy job are naturally excluded; `quota_status` / `_active_reservations` filter by org, kind and period. Advisor tests only read `WHERE generation_job_id = :j`. |
| 6 | Reservations created elsewhere | **No.** Only `billing/reservation.py:171` |
| 7 | Migrations or scripts querying the column | Only 0088 (create) and 0089 (RLS policy on `organization_id`). No scripts. |
| 8 | Plan limits | **Database-backed** (`plan_quota`, seeded in 0033; a missing row means unlimited, `plan_service.quota_for`). `plan_catalog.py` holds display quotas for analytics kinds only. |
| 9 | Usage-kind validation | DB CHECK only on `usage_event.kind` (`ck_usage_event_kind`, last set by 0034). `quota_reservation.usage_kind` and `plan_quota.usage_kind` are unconstrained. App: `UsageKind` `Literal` (`billing/schemas.py`). |
| 10 | Extendable without rewriting history? | **Yes.** All changes are nullable additions plus constraints that existing rows already satisfy. |

**Also relevant:**
- The gateway job's `user_id` is an **untyped `String(255)` with no FK**; tests even store `"u"`. It can't back a typed relationship.
- `users.id` is a UUID.
- Precedent: `usage_event.user_id UUID → users ON DELETE SET NULL`.

## 3. Migration design and exact schema changes

`alembic/versions/0094_quota_reservation_gateway.py`, upgrade. Additive, in a single transaction:

| Step | DDL | Effect on existing rows |
|---|---|---|
| 1 | `ALTER COLUMN generation_job_id DROP NOT NULL` | Catalog-only; values kept |
| 2 | `ADD COLUMN creative_generation_job_id UUID NULL` + FK `quota_reservation_creative_generation_job_id_fkey` → `creative_generation_job(id) ON DELETE CASCADE` | NULL; no rewrite |
| 3 | `ADD COLUMN user_id UUID NULL` + FK `quota_reservation_user_id_fkey` → `users(id) ON DELETE SET NULL` | NULL; no rewrite |
| 4 | `CHECK ck_quota_reservation_one_job: num_nonnulls(generation_job_id, creative_generation_job_id) = 1` | Already satisfied (every row has a legacy job) |
| 5 | `UNIQUE uq_quota_reservation_creative_job (creative_generation_job_id)` | NULLs distinct, so legacy rows are unaffected |
| 6 | `CREATE INDEX ix_quota_reservation_user_kind_created ON quota_reservation (user_id, usage_kind, created_at) WHERE user_id IS NOT NULL` | Legacy rows (no user) not indexed |
| 7 | `usage_event` CHECK `ck_usage_event_kind` += `'image_generation'` (the 10 existing kinds kept) | Unchanged |

**Foreign-key names.** The explicit FK names equal PostgreSQL's defaults, matching how 0088's unnamed FKs appear. The ORM declares them unnamed, as for the existing FKs, so `alembic check` is clean.

**ORM** (`billing/models.py` `QuotaReservation`):
- `generation_job_id` → `Mapped[uuid.UUID | None]`, `nullable=True`.
- New `creative_generation_job_id` and `user_id`.
- The new UNIQUE, CHECK and partial `Index(..., postgresql_where=text("user_id IS NOT NULL"))`, declared exactly as in the migration.

**App kind:** `UsageKind` (`billing/schemas.py`) gains `"image_generation"`.

## 4. Design decisions

**One table.** No second reservation subsystem. A gateway job owns a reservation through the **same** table, lifecycle states, CHECKs and RLS policy (0089's policy keys on `organization_id`, so it covers the new rows unchanged and stays dormant).

**Exactly one owner.** `num_nonnulls(...) = 1` rejects both references and neither reference at the database level. It is available on PG 9.6+.

**Gateway FK `ON DELETE CASCADE`.** This mirrors the legacy reference and the model's own stated rule: *"a reservation is a transient hold tied to its job's lifecycle … the durable consumption record is the `UsageEvent`"*.
- A reservation therefore can **never be detached** from its job: `SET NULL` would violate the CHECK, and the row is removed with the job instead.
- Application code never deletes gateway jobs; only tenant deletion cascades.

**User attribution `UUID → users(id) ON DELETE SET NULL`.** Typed, and consistent with `usage_event.user_id`. It isn't redundant: the gateway job's `user_id` is an untyped string with no FK. Deleting a user keeps the reservation, unattributed.
- **Not settable from client input by design.** No API accepts it; CS-4.3.3 must set it from the authenticated `tenant.user_uuid`. This is an *application-level* guarantee.

**Indexes: the smallest practical set.**
- `uq_quota_reservation_creative_job`: one reservation per gateway job, and the lookup-by-job index (settle / release).
- `ix_quota_reservation_user_kind_created` (partial): the CS-4.3.3 per-user daily query, `SUM(quantity) WHERE user_id = ? AND usage_kind = 'image_generation' AND created_at >= <day start> [AND organization_id = ?] AND state …`. With `user_id` leading, it serves both daily-cap scopes still open for decision: per user, or per org + user.
- The existing `ix_quota_reservation_org_kind_period_state` is unchanged and still serves monthly capacity for any kind.
- No index was added for brand or state alone. The legacy write path pays nothing for the partial index, because legacy rows carry no user.

## 5. Usage-kind decision and plan-limit implications

**Decision (yours): new kind `image_generation`, with no plan limits seeded.**
- `ck_usage_event_kind` and `UsageKind` include it, so CS-4.3.3 can record image usage separately from the shared text `generation` pool.
- **No `plan_quota` rows are seeded.** I invented no prices or allocations. Under the existing `quota_for` semantics a missing row means unlimited, so **at plan level every plan, including `early_access`, is explicitly unlimited for images.** This is documented here, not silent.
- The **binding control will be the always-on per-user daily cap** (`image_render_daily_cap`, 20) in CS-4.3.3, independent of plan and of `billing_enforce_limits`.
- **Finance or product can set monthly image limits at any time by inserting `plan_quota` rows**, with no deploy (plan limits are DB-tunable).

**Deviation from the option wording (flagged).** I did **not** add `image_generation` to `USAGE_DISPLAY_NAMES`.
- **Precedent:** the other metered product kinds (`generation`, `campaign`, `lead`) aren't in it either.
- **Why it matters:** `plan_catalog.all_usage_kinds()` iterates that dict to build the billing usage summary (`billing/service.py:295`), so adding it would have **changed an existing API response**.
- **Untouched:** `METERED_KINDS` and the usage summary.

## 6. Existing-data compatibility

- **Nothing historical changes.** No historical row is modified, there is no backfill and no table rewrite.
- **Constraints already hold.** Existing rows already satisfy every new constraint.
- **Locking.** ALTER TABLE takes brief ACCESS EXCLUSIVE locks on `quota_reservation`, and the two new FKs take SHARE ROW EXCLUSIVE on `creative_generation_job` and `users`.
- **Why plain DDL is safe in production.** `quota_reservation` is introduced by 0088 in the same **unmerged** release batch (PR #3: 0084–0092; `main` is at 0083). It is empty when 0094 runs there, so plain, transactional DDL is safe and keeps the migration atomic; no `CONCURRENTLY` is needed.

## 7. Verification

**Setup:**
- **Clusters:** disposable, ports 5616 / 5611, UTF8, C locale; since removed.
- **Lifecycle runs:** used a dedicated per-run database (`aicmo_l94`), dropped afterwards.
- **Isolation:** no persistent or production database was touched.
- **Providers:** no paid calls.

| Check | PostgreSQL 16.16 | PostgreSQL 17.11 |
|---|---|---|
| Fresh DB: `alembic upgrade head` from base | exit 0, `0094_quota_reservation_gateway (head)` | same |
| `alembic check` | "No new upgrade operations detected" | same |
| `tests/db/test_migration_revisions.py` (single head, id ≤ 32 chars) | 3 passed | (graph is version-independent) |
| 0094 schema tests (`tests/creative/test_gateway_idempotency_index_pg.py`, 17 existing + **12 new**) | **29 passed** | **29 passed** |
| **Lifecycle script** (existing data → upgrade → refused downgrades → downgrade → re-upgrade) | **32/32 passed** | **32/32 passed** |
| Billing / reservation regression: `tests/billing tests/advisor tests/generation tests/db` **with Redis** | **357 passed**, 1 skipped (opt-in real-provider smoke) | **357 passed**, 1 skipped |
| `tests/billing/test_quota_reservation_pg.py` + `_rls_pg.py` | 24 passed, **0 skipped** | — |
| **Full backend suite** (PG + Redis) | see §12 | see §12 |

**The 12 new schema tests cover:**
- the catalog matches the design: nullability, FK targets and delete rules, CHECK definition, UNIQUEs, partial index definition, and the kind CHECK (`image_generation` plus the existing kinds);
- legacy reservation accepted, and gateway reservation accepted;
- both references rejected, and neither rejected (`ck_quota_reservation_one_job`);
- duplicate gateway reservation rejected (`uq_quota_reservation_creative_job`), while another gateway job is independent;
- unknown user and unknown gateway job rejected (FK);
- deleting the gateway job removes its reservation, so it's never detached;
- deleting the user keeps the reservation with `user_id = NULL`;
- `usage_event` accepts `image_generation` and still rejects unknown kinds;
- the ORM round-trips a gateway reservation.

**Lifecycle script, per PG version.** The 32 checks:
1. Upgrade to 0093, then seed **6 legacy reservations across 2 orgs in all 5 states**, with legacy jobs and usage events.
2. Upgrade to 0094. Then confirm:
   - every historical reservation and usage row is **byte-identical**;
   - the new columns are NULL and every row still references its legacy job;
   - the legacy capacity aggregate is unchanged;
   - the legacy reconcile JOIN still sees all 6 rows;
   - the legacy settle-by-job pattern still matches;
   - all 5 FKs are present and validated.
3. Structural checks: a gateway reservation is accepted, and a second reservation for a reserved legacy job, both references, neither reference, a duplicate gateway reservation, an unknown user or gateway job are all rejected. `image_generation` usage is accepted.
4. **The downgrade refuses, changing nothing,** while a gateway reservation exists, while an `image_generation` usage event exists, and while a user attribution exists. Historical rows stay identical after each refusal.
5. With the blockers removed, the downgrade to 0093 succeeds: rows identical, columns removed, `generation_job_id` NOT NULL restored, 0094 constraints gone (the legacy UNIQUE kept), and the kind CHECK restored, so `image_generation` is rejected again.
6. Re-upgrade to 0094: rows identical, constraints back, `alembic check` clean.

**Commands** (from `apps/api`):
- `DATABASE_URL=… python -m alembic upgrade head|check|current`
- `DATABASE_URL=TEST_DATABASE_URL=… pytest <targets>`
- `python verify_0094.py <port>` (a local verification tool; see §10)

## 8. Downgrade policy

The downgrade is **non-destructive**:
- **Refusal.** It locks the table and **raises** if any gateway reservation, any user attribution or any `image_generation` usage event exists. Reversing would require deleting real reservation or usage data, so it refuses rather than delete anything.
- **Exact reversal.** With none present, it is the exact reverse of the upgrade.
- **Config rows.** Operator-added `plan_quota` rows for `image_generation`, if any, are left in place. They are harmless, because `plan_quota.usage_kind` is unconstrained.
- **Policy (as for 0093).** Once gateway reservations exist, **roll back application code, not this schema**.

## 9. Financial integrity review

| Question | Schema guarantee | Application-level (CS-4.3.3) |
|---|---|---|
| Can legacy reservations still be created? | **Yes** (tested; `reserve_and_create_job` and the legacy suites unchanged and green) | — |
| Can gateway reservations be created structurally? | **Yes** (tested) | No code creates them yet |
| Two reservations for one gateway job? | **No** (`uq_quota_reservation_creative_job`) | — |
| Reservation detached from its job? | **No.** The CHECK forbids "no job"; CASCADE removes it with the job | — |
| Both or neither job? | **No** (`ck_quota_reservation_one_job`) | — |
| Invalid org / brand / user combination? | **Partly.** Each reference must exist (FKs), but the schema does **not** prove brand ∈ org, user ∈ org, or reservation org = job org | Must create the reservation in the gateway's claim transaction from the server-side `tenant` (org, brand, user), as `reserve_and_create_job` does. Optional hardening: composite FKs (would need a new unique key on `creative_generation_job(id, organization_id)`) |
| Atomic daily-cap reservations? | **Supported:** per-user partial index plus the unique-per-job constraint | Needs a transaction advisory lock per (user[, org], UTC day), like the existing per-(org, kind, period) lock |
| Can the existing lock pattern cover gateway jobs? | Yes. `pg_advisory_xact_lock(hashtextextended(key))` is key-based, independent of the job table | Add the gateway reservation entry point reusing `_acquire_quota_lock` / `_check_capacity_or_reject` |

**Daily spend controls are not implemented by this milestone.**

## 10. CI coverage

- **0094 schema tests are covered.** They're appended to `tests/creative/test_gateway_idempotency_index_pg.py`, which is **already in** `security.yml`'s `tenant-invariants` list and in the gateway skip guard's `REQUIRED` set. So they run on PG 16 in CI, and a silent skip fails the job. **No workflow change.**
- **Fresh-database migration is covered.** CI's `alembic upgrade head` step applies 0094.
- **Not in CI:**
  - The **lifecycle script** (existing data, downgrade, re-upgrade) is a local verification tool, kept out of the repo deliberately, because running downgrades in the shared CI database would interfere with other suites. Its results are recorded above.
  - **`tests/billing` isn't in CI's explicit list.** That's a pre-existing gap, not introduced here; it was run locally (§7).
  - **`alembic check` isn't a CI gate** either.
- **GitHub Actions has NOT run this change.**

## 11. Deployment prerequisites

1. **PR #3 must be merged first:** 0084–0092 (incl. 0088 / 0089, which create `quota_reservation`) aren't on `main`, which is at 0083. Then 0093 and 0094 from this branch.
2. Migrations run at API boot (`start.sh`). Rehearse 0084 → 0094 on a staging copy with a backup, and check `alembic check`.
3. **Optional (finance decision):** `plan_quota` rows for `image_generation`. If none, the plan level is unlimited and the daily cap is the bound.
4. **No runtime config is required for 0094 itself.**

## 12. Full backend suite

| | PostgreSQL 16.16 | PostgreSQL 17.11 |
|---|---|---|
| `pytest tests` with PG + Redis (re-run on the final code, after formatting-only edits) | **3282 passed, 2 skipped, 0 failed** | **3282 passed, 2 skipped, 0 failed** |

The total is 3,284 (passed + skipped) = the CS-4.3.1 baseline of 3,272 + 12 new tests.
- **Skips:** with Redis wired, the previously Redis-gated tests now run. The 2 remaining skips are:
  1. `tests/generation/test_real_provider_smoke.py:47`: **opt-in**. It needs `GEN_REAL_PROVIDER_SMOKE=1` and spend-capped staging credentials.
  2. `tests/test_backup_restore.py:33`: **environment-gated, not opt-in**. It skips when no Docker container named `ai-cmo-postgres` is running.

  > **Correction (made during CS-4.3.3).** This line originally called both skips "opt-in" but named only the first. The CS-4.3.2 runs were made without `-rs`, so their logs recorded the skip count but not the skip names. The second skip was identified in CS-4.3.3 by re-running the full suite with `-rs` on both PostgreSQL versions. That run used the same environment and an unchanged CS-4.3.2 tree, confirmed by sha256. So this is verified by reproduction, not from the original logs. Only this documentation changed; no CS-4.3.2 code or test changed.
- **Re-verification:** after the last formatting-only edits, the fresh base→0094 upgrade, `alembic check` and the 32-check lifecycle script were all re-run on both versions, with identical results.

## 13. Exact files changed

- `apps/api/alembic/versions/0094_quota_reservation_gateway.py` (**new**)
- `apps/api/aicmo/modules/billing/models.py`: `QuotaReservation` columns, constraints and index
- `apps/api/aicmo/modules/billing/schemas.py`: `UsageKind` += `image_generation`
- `apps/api/tests/creative/test_gateway_idempotency_index_pg.py`: 12 schema tests
- `docs/production/CS-4.3.2_FINANCIAL_RESERVATION_SCHEMA.md` (this report)

**No change** to gateway runtime code, billing runtime code (`reservation.py`, `billing_live.py`, `service.py`), plan seeds, `METERED_KINDS`, display names, frontend, CI, or any other product.

## 14. Remaining limitations

- **Not implemented:** the lifecycle (reserve / settle / release / reconcile for gateway jobs), the daily cap, the org spend ceiling, cost accounting (CS-4.3.3 / 4.4).
- **Unsecured:** other direct image paths (CS-4.3.6).
- **Unlimited plan level:** `image_generation` is unlimited at plan level until `plan_quota` rows are set (decision recorded).
- **Org/brand/user consistency** is application-level only (§9).
- **`reconcile_reservations` ignores gateway reservations** (INNER JOIN to `generation_jobs`). That's correct today, since none exist; CS-4.3.3 must add the gateway branch.
- **The `expired` reservation state is still never set by any code** (pre-existing, CS-4.3.0 Q10).
- **The downgrade refuses** once gateway data exists (by design).
- **Lifecycle verification is local only;** GitHub Actions is unverified; pyright was not run (the pinned 1.1.409 isn't cached, and fetching it would be a download).

## 15. CS-4.3.3 integration requirements

1. **Gateway reservation entry point.** A sibling of `reserve_and_create_job`, reusing `_resolve_period`, `_acquire_quota_lock` and `_check_capacity_or_reject`. It runs inside the gateway's T0 claim transaction (alongside the CS-4.3.1 admission), **only when the job was created**, and sets:
   - `creative_generation_job_id = job.id`;
   - `user_id = tenant.user_uuid`;
   - `usage_kind = 'image_generation'`;
   - `quantity` = the number of models in the request (currently 1).
2. **Daily cap.** An advisory lock per (user[, org], UTC day) plus `SUM(quantity)` over `ix_quota_reservation_user_kind_created` for states {active, reconciliation_required, settled}, compared to `image_render_daily_cap`. Always on.
   - **Still to decide:** scope (per user, or per org + user), and window (UTC day, or rolling 24 h).
3. **Settle / release / retain from gateway row phases.**

   | Phase | Reservation state |
   |---|---|
   | `stored` / `storage_pending` / `result_lost` / `result_unusable` | settled, plus one `usage_event` of kind `image_generation` |
   | `provider_failed` / abandoned `prepared` | released |
   | `provider_unknown` | `reconciliation_required` (retained) |
4. **Reconcile.** Extend `reconcile_reservations` with a gateway branch (it currently joins only `generation_jobs`).
5. **Correlation.** `usage_event.generation_job_id` references `generation_jobs`, so a gateway usage event correlates through metadata, or a follow-up column.
6. **Tests.** New gateway reservation tests must go in a module that CI already runs, or the workflow list must be updated (§10).
