# CS-4.3.3 — Atomic Financial Reservation Lifecycle (Creative Gateway)

| | |
|---|---|
| Branch | `feature/creative-studio-cs3-image-mvp` |
| Baseline HEAD | `c63116d7cd29f29142f421db4e683f6691457207` (CS-4.3.1). CS-4.3.2 (migration 0094) and CS-4.3.3 are committed together on top of it |
| Status | **Implemented and locally verified on PostgreSQL 16.16 and 17.11. Committed locally together with CS-4.3.2 in `feat(creative-studio): add atomic financial reservations`. Not pushed, not CI-verified, not deployed. Not production-ready until the §15 prerequisites are met.** |
| Migration | None. CS-4.3.3 uses the 0094 schema as delivered; 0094 was **not** modified. |

**Invariant delivered:** no new paid Creative Gateway provider call can start without a committed reservation. The gateway job and its reservation are written in the same claim transaction, and the provider is called only after that transaction commits.

Each result below is classified as **Implemented**, **Locally tested** (unit or fake session), **PostgreSQL verified** (real PG 16 + 17), **CI verified**, **Production verified** or **Deferred**. Nothing in this milestone is CI verified or production verified: GitHub Actions has not run this work.

---

## 1. Architecture and transaction boundaries

The same flow serves keyed (`submit_generation`) and keyless (`run_generation`) requests:

```
POST /api/v1/creative/gateway/generations
 ├─ require_permission → TenantContext (user is a member of the org; brand belongs to the org)
 ├─ CS-4.3.1 per-IP rate limit (middleware)
 └─ service
     1. validate + plan (max 1 model per request — CS-4.3.1)
     2. keyed only: read-first idempotency lookup → hit = replay/409 (no billing call at all)
     3. resolve_creative_period(org)        ← OWN short session, before the claim
     4. CLAIM TRANSACTION (T0) ─────────────────────────────────────────────
        a. INSERT job (keyed: ON CONFLICT on the 0093 unique index)
        b. if this request created the job:
             reserve_creative_job:
               · org ceiling configured? → refuse (402), nothing written
               · pg_advisory_xact_lock(org, user, UTC date)
               · count today's attempts → 20 reached? → refuse (429)
               · (billing_enforce_limits) plan-level capacity check (existing rule)
               · INSERT quota_reservation (active, creative_generation_job_id, user_id)
             CS-4.3.1 per-user admission (10/min)
           any failure → ROLLBACK (job + reservation vanish together)
        c. COMMIT  ← job and reservation become visible together; advisory lock released
     5. provider call (no DB lock held)
     6. every later phase change: own transaction, job row FOR UPDATE, reservation
        transition in a SAVEPOINT of that same transaction
```

- **Why step 3 runs in its own session.** `ensure_subscription` may provision a subscription lazily, and on a provisioning race it calls `session.rollback()`. Inside the claim transaction, that rollback would discard the new job and release the quota lock. Resolving the period first, in a separate short session, removes that hazard.
- **Why the reservation precedes per-user admission.** A request refused by the daily cap or org ceiling consumes no rate-limit token. A request refused by admission rolls the reservation back with the job.
- **No lock across the provider.** The advisory lock is transaction-scoped and released at the T0 commit, before step 5.

Code: `apps/api/aicmo/modules/billing/reservation.py:353-686` (new, appended section) · `apps/api/aicmo/modules/creative/gateway/service.py:386-446` (decision table + seams), `:498/517` (keyless), `:667/689` (keyed) · `router.py:243-268` (HTTP mapping).

Classification: **Implemented · PostgreSQL verified.**

## 2. Reservation state machine

The existing `quota_reservation` states are reused unchanged. A single pure function, `reservation_target(results)` (`service.py:396`), maps the job's row phases to a target. Both the inline lifecycle and the reconciliation sweep use it.

| From | Evidence in the job's rows (precedence top → bottom) | To | `usage_event` | `reconcile_reason` |
|---|---|---|---|---|
| `active` / `reconciliation_required` | any row `storage_pending`, `stored`, `result_lost` or `result_unusable` | `settled` | **exactly one** `image_generation` event | `provider_returned_result` |
| `active` | otherwise, any row `provider_unknown` | `reconciliation_required` (retained) | none | `provider_outcome_uncertain` |
| `active` | otherwise, **all** rows `provider_failed` | `released` | none | `no_generation:<codes>` |
| any | otherwise (a row still `prepared` / `provider_started`, or no rows) | unchanged | none | — |
| `reconciliation_required` | anything except a returned result | unchanged (**never auto-released**) | none | — |
| `settled` / `released` | — | terminal | — | — |

- Transitions are conditional UPDATE … RETURNING statements, so a repeated or concurrent transition is a no-op. The usage event is written only by the call that actually made the transition (`reservation.py:547`).
- Each transition records `settled_at` or `released_at`, plus a ≤64-character reason code. The job's row history is never rewritten, so the job stays auditable.
- `expired` is not used for gateway reservations, and no existing sweep writes it.

Tests: `test_provider_outcome_drives_the_reservation` (5 outcomes), `test_lifecycle_transitions_are_idempotent`, `test_a_retained_reservation_is_never_auto_released`, `test_reservation_target_decision_table` (17 cases).
Classification: **Implemented · PostgreSQL verified.**

## 3. Daily cap scope and UTC semantics

- **Scope:** `(organization_id, user_id, usage_kind='image_generation', UTC calendar day)`.
- **Limit:** 20, from the existing setting `image_render_daily_cap` (default 20). No new setting was introduced.
- **Clock:** the **database** clock. The day is `(now() AT TIME ZONE 'UTC')::date`; the window is `[D 00:00Z, D+1 00:00Z)`. `created_at` is stamped by the same transaction-start `now()`, so the count and the stamp can never disagree. No client timestamp is used.
- **What counts:** reserved units in state `active`, `reconciliation_required` or `settled`. `released` (never reached, or explicit refusal) does not count. Rejected requests write nothing. Replays create nothing.
- **Rejection:** HTTP **429**, with `Retry-After` set to the seconds until midnight UTC:

  ```json
  {"detail": "You've reached today's limit of 20 image generations. It resets at midnight UTC.",
   "scope": "image_daily", "code": "daily_image_limit_reached",
   "limit": 20, "resets_at": "2026-12-27T00:00:00+00:00"}
  ```

  The body carries no counts and no other tenant's data; a test pins its exact key set.

Tests: 19→1 accepted, 20→0, 23:59:59 yesterday vs 00:00:00 today, per-state counting, per-user, per-org, keyless.
Classification: **Implemented · PostgreSQL verified.**

## 4. Concurrency strategy

| Race | Mechanism | Proof |
|---|---|---|
| Different keys, same user and org (tabs, processes) | `pg_advisory_xact_lock(hashtextextended('quota:image_generation:day:{org}:{user}:{date}', 0))` serialises check + insert. Under READ COMMITTED, the count runs after the lock is held, so it sees the previous holder's committed reservation. | 19 seeded + 3 concurrent → exactly `[201, 429, 429]`; 1 provider call |
| Same key, concurrent | 0093 unique index: losers block on the INSERT, see `created=False`, and replay. They never reserve. | 19 seeded + 5 concurrent same-key → one 201, no 429, one reservation |
| Different users, same org | Separate lock keys; independent caps | 2 users × 2 concurrent at 19 → `[201, 201, 429, 429]` |
| Same user, two orgs | Org is part of the key; independent caps | 2 orgs × 2 concurrent at 19 → `[201, 201, 429, 429]` |
| Plan-level monthly check (when enforced) | Existing `_acquire_quota_lock` + `_check_capacity_or_reject` | unchanged legacy suites |

- **Lock order** is the same for every request: job INSERT → day lock → (plan lock) → reservation INSERT. Each transaction takes at most one day lock, so no lock cycle is possible.
- A 64-bit hash collision would only add serialisation. It cannot produce a wrong count, because the count query filters on the real columns.

Mutation check: removing the advisory lock (M1) fails 3 tests.
Classification: **Implemented · PostgreSQL verified.**

## 5. Idempotency behaviour

| Case | Result | Reservation |
|---|---|---|
| Same key + same payload (sequential) | original job, HTTP 200, answered by the read-first lookup **before** any billing call | none added |
| Same key + same payload (concurrent) | one 201, the rest replay | exactly one |
| Same key + different payload | existing 409 `idempotency_key_reused` (unchanged) | none added |
| Replay while the user is at 20/20 | still served (a replay is not a new attempt) | none added |

A request that loses the same-key race resolves the period (step 3) before it discovers the winner. That is one extra short read; it never reserves.

Mutation check: making race losers reserve (M3) fails 4 tests.
Classification: **Implemented · PostgreSQL verified.**

## 6. Organization ceiling — implementation status

- **Existing mechanism:** `video_org_monthly_budget_cents`. It is a deployment-wide setting, applied per organization by `creative/cost.py:org_budget_exceeded`, which sums `creative_cost_event.cost_cents` month-to-date. The default is `0`, meaning no ceiling. No second billing system was introduced.
  - **What it controls today:** the month-to-date creative-spend check on the **video render paths** (`creative/router.py:136`, `creative/design/video.py:56`), and now the gateway image gate below.
  - The config comment in `config.py:252` reads "0 = use plan default", but **no plan-level monetary default exists**. `org_budget_exceeded` treats `0` as unbounded ("use plan default later"), so `0` means no ceiling anywhere.
- **Gap:** gateway image generations record `cost_cents=None` (cost unknown). Provider cost accounting is CS-4.4.
- **Approved decision ("honour it, fail closed"):** when the setting is `> 0`, every new gateway image generation is refused **before** any job, reservation or provider call. The response is HTTP **402**: `{"detail": "Image generation is paused because your organization's spending limit can't be verified for images yet. Please contact your administrator.", "code": "org_budget_unverifiable"}`. Unknown cost is never treated as zero, and no price is invented.
- **When the setting is `0`** (the default): the ceiling is not configured, so only the 20/day cap and the plan rule apply.
- **Unavailable data** (the period or subscription cannot be resolved; the count query fails): HTTP **503** with a generic retry message. No internal text is exposed, and no job or provider call happens.
- **Unresolved dependency:** a real monetary ceiling needs CS-4.4 cost accounting plus a finance decision on prices.

Classification: **Implemented (fail-closed gate) · PostgreSQL verified · real monetary enforcement Deferred (CS-4.4).**

## 7. Provider outcome handling

Outcome classification is the CS-4.1a executor's and is unchanged. CS-4.3.3 only maps the resulting phases.

| Provider situation | Row phase | Reservation | Counts toward the daily cap |
|---|---|---|---|
| Never reached (`not_submitted`, connection refused, no executor configured) | `provider_failed` | released | no |
| Explicit refusal before generation (e.g. `content_policy_violation`, rejected request) | `provider_failed` | released | no |
| Ambiguous (deadline or timeout after send, disconnect, crash recovered as abandoned) | `provider_unknown` | **retained** (`reconciliation_required`) | **yes** |
| Responded but unusable (`result_unusable`) | `result_unusable` | settled (approved policy) | yes |
| Image returned | `storage_pending`, then `stored` | **settled at capture**, before storage | yes |
| Image returned, storage later lost | `result_lost` | stays settled | yes |

Storage failure never releases a reservation (`test_storage_failure_after_provider_success_keeps_it_consumed`). No path re-invokes the provider: retry and recovery behaviour is unchanged.

Mutation checks: settling a refusal (M5) fails 6 tests; releasing a retained reservation (M4) fails 1.
Classification: **Implemented · PostgreSQL verified.**

## 8. Reconciliation behaviour

- **Primary path:** inline. Every phase change applies its transition in the same locked transaction, at the six call sites in `service.py` (`:829, :908, :964, :1038, :1052, :1276`).
- **Backstop:** `reconcile_creative_reservations` (`reservation.py:616`). It is called from `monitor_system_cron`, the existing every-minute ARQ cron (`health.py:206-216`), **after** the CS-4.1a gateway recovery sweep (`health.py:174`) has moved abandoned rows to a definitive phase.
  - **Candidates:** gateway rows only (INNER JOIN `creative_generation_job`, `creative_generation_job_id IS NOT NULL`). That covers every `active` reservation, plus retained reservations only while the job is unfinished or already shows a returned result. Oldest `updated_at` first, batch of 100.
  - **Per candidate:** org-scoped RLS context, job `FOR UPDATE`, the same `reservation_target`, a conditional transition, commit. Discovery uses the documented read-only RLS bypass; writes never do.
  - It never calls a provider, never auto-releases, and acts only on explicit evidence; rows still in flight are left untouched. Repeated runs are no-ops, and the usage event is written exactly once.
- **Defect found and fixed during this milestone.** The first version selected every `active`/`reconciliation_required` reservation, oldest first. A retained reservation of a finished job never changes, and its no-op does not bump `updated_at`. More than 100 of them would therefore have permanently held the head of the batch and starved every newer reservation that needed settling. The fix is the candidate filter above. Regression test: `test_retained_reservations_cannot_starve_the_reconcile_batch`, which failed before the fix and passes after; mutation M11 restores the old filter and fails it.
- **Missing job:** the reservation is deleted by `ON DELETE CASCADE` (0094), so nothing is left to reconcile (tested).
- **Legacy reconciliation:** untouched. The gateway sweep never visits legacy rows, and legacy `reconcile_reservations` still settles legacy rows (`test_legacy_reservations_are_untouched_by_gateway_reconcile_and_still_settle`). Legacy `settle_reservation` filters on `generation_job_id`, which is NULL for gateway rows, so it cannot touch them either.
- **Needs operator intervention:** retained reservations of finished jobs (a `provider_unknown` row; job status `outcome_unknown`, `failed` or `partial`). Whether the provider billed can only be settled against the provider's own usage records. There is no tooling for this yet (deferred). To list them:

  ```sql
  SELECT r.id, r.organization_id, r.creative_generation_job_id, r.created_at, r.reconcile_reason
  FROM quota_reservation r JOIN creative_generation_job j ON j.id = r.creative_generation_job_id
  WHERE r.state = 'reconciliation_required'
    AND j.status IN ('succeeded','partial','failed','outcome_unknown');
  ```

Tests: all gateway states (7 cases, including recovering and in flight), repeated runs, missing job, ambiguous, legacy regression, starvation, retained-then-settleable.
Mutation check: reconcile settling everything (M10) fails 1 test.
Classification: **Implemented · PostgreSQL verified · operator tooling Deferred.**

## 9. Backward compatibility

- **Legacy billing:** `reserve_and_create_job`, `settle_reservation`, `reconcile_reservations`, `quota_status`, the capacity rule and existing usage kinds are unchanged. The `reservation.py` diff appends a new section and widens imports. `billing_enforce_limits` keeps its default. No `plan_quota` rows were added, so the image kind is unlimited at plan level, as approved.
- **Untouched:** the Visuals render quota (per brand, rolling 24h), the video daily cap (5), and `USAGE_DISPLAY_NAMES`. `image_generation` is intentionally not displayed yet.
- **API:** the 429 gains a new `scope: "image_daily"` variant (additive). 402 and 503 are new responses on this endpoint only, and OpenAPI is updated. The existing 429 scopes (`ip`, `user`) and the 409 are unchanged.
- **Tests:** 20 existing unit tests drive the lifecycle with a fake session that cannot execute SQL, or with tenants that have no user. They now patch the reservation seam with `tests/creative/reservation_fakes.py`; production code is unchanged by this. They are 2 in `test_gateway.py`, 17 through the shared `_wire` helper in `test_gateway_cs41a.py`, and 1 in `test_gateway_idempotency_service.py`. Real reservation behaviour is covered by the PG module.
- **Frontend:** `submitErrorMessage` gained two specific messages (§11). Retry, polling, recovery and idempotency logic are untouched.

Classification: **Implemented · PostgreSQL verified** (full suite on both versions).

## 10. Database constraints and indexes (0094, unchanged — how CS-4.3.3 relies on them)

| Object | Role in CS-4.3.3 |
|---|---|
| `uq_quota_reservation_creative_job` | At most one reservation per gateway job. A second insert fails, which surfaces as a 503 and rolls back the job. |
| `ck_quota_reservation_one_job` (`num_nonnulls = 1`) | A reservation links to exactly one of a legacy job or a gateway job, so gateway and legacy rows can never be confused. |
| `ix_quota_reservation_user_kind_created` (partial, `user_id IS NOT NULL`) | Serves the daily count. |
| FK `creative_generation_job_id` → `ON DELETE CASCADE` | A reservation never outlives its job. |
| FK `user_id` → `users ON DELETE SET NULL` | A deleted user's reservations drop out of any per-user count; history is kept. |
| `usage_event` kind CHECK includes `image_generation` | The settle path's usage event is accepted. |
| RLS policy `rls_tenant_isolation_quota_reservation` (0089) | **Dormant by default** (no ENABLE/FORCE; activation is a separate ops action). Proven enforceable for gateway rows with FORCE RLS on a non-superuser role: cross-tenant reads return nothing even when the query names the other org, and cross-tenant inserts are rejected. |

Classification: **PostgreSQL verified.**

## 11. Test results — PostgreSQL 16.16 and 17.11

Environment: disposable local clusters (Homebrew PG 16.16 on :5616, PG 17.11 on :5611), migrated base → `0094_quota_reservation_gateway` (head); disposable Redis on :6392. The fake provider is used throughout: **no paid call is possible**.

| Command (from `apps/api`) | PG 16.16 | PG 17.11 |
|---|---|---|
| `pytest tests/creative/test_gateway_reservation_lifecycle_pg.py` (new, 60 tests), local DSN | **60 passed** | **60 passed** |
| same, CI-style DSN (`aicmo@…` with `PGPASSWORD`) | **60 passed** | **60 passed** |
| same, 5 consecutive runs (stability) | 5/5 green | — |
| CI emulation: the exact `tenant-invariants` path list from `security.yml`, CI env vars, plus the verbatim gateway skip guard on the produced JUnit | **651 passed, 1 skipped**; guard: *252 Creative Gateway tests in 7 modules executed and passed, none skipped* (exit 0) | **651 passed, 1 skipped**; guard: *252 Creative Gateway tests in 7 modules executed and passed, none skipped* (exit 0) |
| `pytest tests/billing tests/advisor tests/generation tests/db` (with Redis) | **357 passed, 1 skipped** (= the CS-4.3.2 baseline) | **357 passed, 1 skipped** (= the CS-4.3.2 baseline) |
| `pytest tests` (full backend, PG + Redis, `-rs`) | **3342 passed, 2 skipped, 0 failed** | **3342 passed, 2 skipped, 0 failed** |

- **Skips:**
  - `tests/generation/test_real_provider_smoke.py:47` is opt-in (staging credentials).
  - `tests/test_backup_restore.py:33` is environment-gated: it needs a Docker container named `ai-cmo-postgres`.
  - No gateway test skips.
- **Count reconciliation:** the CS-4.3.2 total was 3,284 (3,282 passed + 2 skipped). This milestone adds 60 tests, for 3,344 = 3,342 passed + 2 skipped on both versions.
- **Mutation battery** (11 deliberate defects, each must fail tests; sources restored and verified by sha256 after every run): M1 no advisory lock (3 failed) · M2 `settled` not counted (16) · M3 race losers reserve (4) · M4 retained can be released (1) · M5 refusal consumed (6) · M6 reservation after the T0 commit (4) · M7 org ceiling ignored (3) · M8 cap not per org (2) · M9 rolling 24h instead of UTC day (10) · M10 reconcile settles everything (1) · M11 retained rows starve the batch (1). **All 11 killed.**
- **Frontend** (`apps/web`): `pnpm test` **942 passed** (2 new) · `pnpm typecheck` exit 0 · `pnpm lint` exit 0 (0 errors, 21 pre-existing warnings, none in changed files) · `pnpm build` compiled successfully.
- **Lint:** ruff check and format at parity with HEAD on every changed file (0 new findings, no new format drift). Both new files are clean.
- **Type-check:** **not run.** The pinned pyright 1.1.409 is not installed, and per instruction no tool was downloaded. Pyright status is **unverified**.

Classification: **PostgreSQL verified** (both versions). **Not CI verified.**

## 12. Known limitations

1. **No real monetary ceiling for images.** With a ceiling configured, image generation is paused rather than budgeted (§6).
2. **Shared setting.** `image_render_daily_cap` also drives the Visuals render cap (per brand, rolling 24h). Changing it changes both.
3. **Units, not money.** A reservation unit is one accepted attempt per model; with max 1 model, one per request. It carries no price.
4. **Conservative over-count after a failed transition.** If a transition's SAVEPOINT fails, the reservation stays `active` and keeps counting toward today's cap until the per-minute sweep repairs it.
5. **Retained reservations need a human** (§8), and there is no admin tooling yet.
6. **Re-scanning.** In-flight `active` reservations are re-examined every minute until their job finishes. This is bounded by concurrent in-flight jobs; the recovery sweep finishes abandoned ones.
7. **DB-level RLS is dormant** unless ops activates it. Isolation is enforced primarily by the server-resolved `TenantContext` and explicit org filters. RLS is a proven second layer, not yet an active one.
8. **The UI says "midnight UTC"** without converting it to the user's local time.
9. **Lazy subscription provisioning.** A new request's period resolution may provision a subscription for an org that has none (existing `ensure_subscription` behaviour, now also reached from the gateway).

## 13. Remaining risks

| Risk | Severity | Mitigation / owner |
|---|---|---|
| Production has `VIDEO_ORG_MONTHLY_BUDGET_CENTS > 0`, so **all** gateway image generation would be paused | High if true | Deployment prerequisite §15. Not checked: production access is out of scope. |
| An executor misclassifying a billed call as `not_submitted` would release a paid attempt | Medium | Classification is CS-4.1a's, covered by its suites; unchanged here |
| Other paid image paths (Design AI edit, campaign builder) do not use this reservation | High | CS-4.3.6 |
| Retained reservations accumulate with no reconciliation against provider billing | Medium | Operator query §8; tooling deferred |
| The CI path has not actually run | Medium | Emulated locally, including the verbatim guard; needs a real GitHub Actions run after commit |
| Pyright unverified | Low | Run the pinned 1.1.409 when available |

## 14. Explicitly deferred work

- **CS-4.4:** provider cost accounting, real per-image cost, and a real monetary org ceiling.
- **CS-4.3.6:** reservation protection for the Design AI edit and campaign-builder image paths.
- Operator tooling/UI for retained reservations, and reconciliation against provider billing records.
- Per-organization configurable limits and plan-level image quotas (needs a pricing decision; no limits invented).
- `image_generation` display name in usage surfaces, and any remaining-attempts UI (no invented values).
- RLS activation (ops), additional providers, video billing, Workflow Studio, redesign.

## 15. Production deployment prerequisites

1. CS-4.3.2 + CS-4.3.3 are committed locally. Push/merge needs separate approval, then a green GitHub Actions `tenant-invariants` run; the new module is in its path list and in the skip guard's `REQUIRED` set.
2. Migration `0094_quota_reservation_gateway` applied to staging, then production (separately approved). **Order: migrate → deploy API and worker.** API code running without 0094 fails closed: every new gateway generation returns 503 and no provider call happens.
3. **Check the production value of `VIDEO_ORG_MONTHLY_BUDGET_CENTS`.** If it is `> 0`, gateway image generation will be paused for every org until CS-4.4. Decide before deploying.
4. Confirm `IMAGE_RENDER_DAILY_CAP` is 20, or unset (default 20). It also affects Visuals.
5. The ARQ worker must be running, since `monitor_system_cron` hosts the backstop sweep.
6. **Monitoring.** Alert on `billing.creative_reservation_transition_failed`, `billing.creative_reconcile_failed`, `billing.creative_reservation_unavailable` and `billing.creative_period_unavailable`. Track the count of retained reservations (query in §8). Logs carry error types and reason codes only: no prompts, keys or internal messages.
7. **Rollback.** Reverting the code leaves reservation rows harmless. The 0094 downgrade deliberately refuses while gateway reservations or `image_generation` usage exist.
8. Run a staging smoke test with dedicated, spend-capped credentials before enabling for users.
