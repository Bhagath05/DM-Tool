# CS-4.1a — Gateway Idempotency and Durable Billed-Result Recovery

| Field | Value |
|---|---|
| Milestone | CS-4.1a (local implementation only) |
| Branch | `feature/creative-studio-cs3-image-mvp` |
| Base HEAD | `88938cab7114c4221e5081519232432b7e6f1811` (unchanged — nothing committed) |
| Database migrations | **NONE** (no Alembic revision, no table/column change; `alembic check` clean at head `0092`) |
| Dependencies | **NONE** added or changed |
| Paid provider calls | **NONE** (OpenAI, Google/Nano Banana: zero calls; every test mocks the provider) |
| Commit / push / PR / deploy | **NOT** committed, **NOT** pushed, **NOT** deployed; PR #2 / PR #3 untouched |

Evidence labels used below: **[implemented]** code exists · **[unit-tested]** mocked-session
tests · **[integration-tested]** real Postgres 17 (disposable cluster, migrated to head) ·
**[provider-verified]** checked against the real provider — *nothing in this milestone is
provider-verified*, by design (no paid calls).

---

## 1. Existing failure mechanism (at `88938ca`)

One POST to `/api/v1/creative/gateway/generations` ran everything in **one request
transaction**: create job → call provider → `storage.put` → `record_cost` → audit → commit.

| # | Failure | Consequence |
|---|---|---|
| F1 | `executor.generate_image` retried after a **local `TimeoutError`** and after any error whose text contained "timeout"/"connection" | An ambiguous request (may already be generating + billing) was **re-sent** → possible second paid image. |
| F2 | The gateway bound **no idempotency scope**, so the adapter sent **no `Idempotency-Key`** | Re-sends were not even nominally de-duplicable. |
| F3 | OpenAI SDK 2.37.0 default `max_retries=2` silently re-sends on timeouts, connection errors, 408/409/429/5xx, **without an idempotency key** (SDK never sets one) — verified by reading the installed SDK source | Up to 3 physical requests per SDK call × 2 executor attempts = **up to 6 paid requests** for one image in the worst case. |
| F4 | The service caught only `GenerationError`; an exception from `storage.put` **after** a billed success propagated | The single transaction rolled back: **job row, usage and image all lost** — billed and silently gone. |
| F5 | `record_cost` swallows its own flush error, which poisons the session | The final commit failed → the **whole job, including the successful image, rolled back**. |
| F6 | One transaction held open across the provider call (≈15–18 s observed) and across every compared model | Long-held transaction; nothing durable before or during the paid call. |
| F7 | No recovery path, no sweeper, no state beyond `running/succeeded/partial/failed` | A crash mid-call left no trace; no way to resume without calling the provider again. |

## 2. Root causes

1. **Retry policy keyed on error text, not on provable submission state** (F1, F3).
2. **No durable record before the paid side effect**: the first commit happened after everything (F4–F7).
3. **Provider success, storage, and accounting were coupled in one all-or-nothing unit**, so any downstream failure erased the upstream billed result (F4, F5).
4. **Reliance on an undocumented provider guarantee** would have been the only defence against re-sends (F2) — and it was not even wired.

## 3. Implemented architecture **[implemented]**

Extends the existing CS-1 gateway + CS-3 image path; no parallel system, no new tables.

| File | Change |
|---|---|
| `apps/api/aicmo/providers/images/base.py` | `ImageRenderRequest.provider_max_retries` (default `None` = SDK default, so the visuals path is unchanged); `ImageRenderResult.provider_request_id`; new `ImageResultUnusableError(RuntimeError)` carrying `usage_tokens`. |
| `apps/api/aicmo/providers/images/openai.py` | Uses `client.with_options(max_retries=…)` only when the caller sets a budget; reads usage **before** validating the payload; missing/undecodable image → `ImageResultUnusableError` (with usage); captures the provider request id; docstring now states Images idempotency is **unconfirmed**. |
| `apps/api/aicmo/modules/creative/design/image_providers.py` | Passes `provider_max_retries` through; returns `provider_request_id`. |
| `apps/api/aicmo/modules/creative/gateway/executor.py` | Rewritten retry policy (§4): typed outcomes `GenerationRejectedError` / `GenerationOutcomeUnknownError` / `GenerationResultUnusableError` (all subclass `GenerationError`); SDK retries disabled (`provider_max_retries=0`); classification reuses the P0-4F.17D `classify_failure`. |
| `apps/api/aicmo/modules/creative/gateway/service.py` | Phased, lock-guarded state machine (§5–§7); durable capture; `recover_job`; `sweep_recoverable_jobs`; read paths `defer(params)`. |
| `apps/api/aicmo/modules/creative/gateway/router.py` | `POST /creative/gateway/generations/{job_id}/recover` (`content.create` + studio gate); `GatewayPersistenceError` → 503. |
| `apps/api/aicmo/modules/creative/gateway/schemas.py` | `ModelResult.phase`, `ModelResult.accounting` (optional) — makes provider success vs. storage vs. accounting separately observable. |
| `apps/api/aicmo/observability/health.py` | Bounded `sweep_recoverable_jobs` added to the existing per-minute `monitor_system_cron` maintenance block (same best-effort pattern as the 17C/17E sweeps). |
| `apps/api/tests/creative/test_gateway_cs41a.py` | New — 31 tests (§9). |
| `apps/api/tests/creative/test_gateway.py` | Two compatibility edits (§9.3). |

No frontend change: the web client types `status` as `string` and renders a non-succeeded
row's plain-language `error`, so the new states display correctly (UX polish is CS-4.7).

## 4. Provider idempotency — guarantees and limitations

**What OpenAI guarantees (checked this milestone; consistent with P0-4F.17B):** the Images
API reference documents **no** `Idempotency-Key` support. The officially documented request
header is `X-Client-Request-Id`, which is for **tracing/support lookups only**, not
de-duplication. Third-party claims of a replay window are **unverified**. Status:
**UNCONFIRMED → treated as no guarantee.** **[not provider-verified]**

**What DM Tool does instead [implemented, unit-tested]:**

| Mechanism | Detail |
|---|---|
| Stable operation identity | `op_id = uuid5(job_id, "creative-gateway:<model_id>")` — stable across internal retries and restarts, distinct per job × model. Stored on the row. |
| Stable key on every physical request | The service wraps the call in `generation_idempotency_scope(op_id)`; the adapter sends `Idempotency-Key: dmtool-gen-<sha256(op_id:image)>`. **Best effort only** — may help if OpenAI honours it; correctness never depends on it. |
| No hidden re-sends | Gateway passes `provider_max_retries=0` → the SDK never re-sends behind our back. |
| Re-send only when provably unprocessed | (a) the connection was **never established** — `httpx.ConnectError` / `ConnectTimeout` / `PoolTimeout` in the **explicit** `__cause__` chain (implicit `__context__` deliberately ignored), or `ProviderPreSubmissionError`; (b) HTTP **429** (rejected before generation), except `insufficient_quota` (definitive). Max **3** physical requests, jittered backoff (≈0.5–1 s, 1–2 s), **same key**. |
| Never re-send | Our own deadline (45 s), connection lost after send, 5xx, 408, 409, unusable response, unexpected executor exception → `provider_unknown` / `result_unusable`. |
| Reconciliation aid | Provider request id (`x-request-id`) stored on successful rows. |

**Limitation:** an `unknown` outcome may have generated and billed an image that DM Tool will
never see; the row says so in plain language and is terminal. Reconciliation against the
provider dashboard is manual. Exactly-once is **not** claimed.

## 5. Recovery state machine

Per operation (one row of `creative_generation_job.results`, keyed by `model_id`):

```
prepared ──claim──▶ provider_started ──┬──▶ storage_pending ──┬──▶ stored
   │                                   ├──▶ provider_failed    └──▶ result_lost
   └──▶ provider_failed                ├──▶ provider_unknown
        (never sent / stale)           └──▶ result_unusable
accounting (independent):  not_applicable | pending ──▶ recorded
```

Transitions are validated (`_TRANSITIONS`; anything else raises `InvalidTransitionError`).
Terminal phases have no outgoing edges.

| Required distinction | Representation |
|---|---|
| Request prepared | `phase=prepared` (committed before any provider call) |
| Provider call started | `phase=provider_started` (committed **before** the call) |
| Provider call succeeded | `phase=storage_pending` + usage + durable capture (one commit) |
| Failed definitively | `phase=provider_failed` / `result_unusable` (usage kept) |
| Outcome unknown | `phase=provider_unknown` (never retried) |
| Result persistence pending | `phase=storage_pending` (+ `storage_attempts`, `storage_next_retry_at`) |
| Result stored | `phase=stored` (capture cleared) |
| Recovery required | job `status=recovering`; row `storage_pending` and/or `accounting=pending`; `storage_exhausted` / `accounting_exhausted` when the automatic budget is spent |

Public row `status`: `running` (prepared/started) · `pending` · `succeeded` · `failed` · `unknown`.
Job `status` (≤16 chars): `running` · `recovering` · terminal `succeeded` · `partial` · `failed` · `outcome_unknown`.
**Terminal jobs are never reopened** — `_finalize` and `_recover` leave them untouched. Rows
written before CS-4.1a (no `phase`) are read as terminal (`stored`/`provider_failed`).

## 6. Transaction and concurrency design **[implemented, integration-tested]**

* **Short transactions.** T0 create job with all rows `prepared` → commit. Per model: T1 claim
  → commit → **provider call with no transaction or lock held** → T2 outcome + capture →
  commit → storage → T3 → commit → accounting txn → commit. Finally T-final status + audit.
* **Row lock + compare-and-set.** Every phase transaction runs `SELECT … FOR UPDATE` (via
  `session.refresh(job, with_for_update=True)`) and re-checks the phase. Only one caller can
  move `prepared → provider_started`; any other gets `gateway.operation.claim_lost` and does
  not call the provider.
* **Proof the lock matters.** The PG concurrency test runs 4 executors on one operation with
  a "race widener" (every claimant waits for the others to read the row before committing).
  Real code: **1** provider call. **Mutation check:** the same test with `FOR UPDATE` removed
  **fails** (multiple calls) — the first version of this test did *not* catch the mutant; it
  was strengthened until it did.
* **RLS.** GUCs are transaction-local (`SET LOCAL`), so each phase transaction re-applies the
  job's own org context via the existing `set_org_context` (no-op while `DB_RLS_ENABLED` is off;
  `creative_cost_event` is in the RLS table set).
* **Expired-object safety.** Identifiers are carried in a plain `_JobRef`, so no attribute load
  happens on an object a rollback expired.
* **Semantics:** at-least-once internal processing with de-duplication — not exactly-once.

## 7. Storage and accounting recovery **[implemented, unit- + integration-tested]**

**Durable capture (why JSONB, and why it is acceptable here).** Storage is the thing that may
be failing, so it cannot also hold the recovery copy; the job row is the only existing durable,
tenant-scoped store already in the transaction path. The capture is written **in the same
commit that records success** (`params.capture[model_id] = {b64, sha256, mime, bytes}`) and:

* is **bounded** — raw bytes ≤ 12 MiB (observed GPT Image PNG ≈ 0.8 MB → ≈1.1 MB base64); an
  oversize result is not captured, and if its storage then fails it becomes an explicit,
  logged `result_lost` (usage kept);
* is **transient** — removed in the same commit that marks the row `stored`;
* is **never loaded on read paths** (`get_job`/`list_jobs` use `defer(params)`), never returned
  by the API (`ModelResult` has no such field), never logged;
* is **integrity-checked** (sha256) before reuse; a corrupt capture stops automatic retries
  (`capture_invalid`) rather than storing bad bytes.

**Storage.** Deterministic key `gateway/{brand}/{job}/{model}.png` → a repeat is an idempotent
overwrite. Inline: 2 attempts. Then `storage_pending` with exponential backoff (30 s · 2ⁿ, cap
1 h) and a 120 s grace so the sweep never races the owning request. Only the exception
**class name** is stored (`last_storage_error`) — never the message (can carry paths/credentials).

**Accounting.** `record_cost` + `accounting=recorded` happen in **one locked transaction**, so
a repeat cannot double-count. Because `record_cost` swallows its own flush error, a failed
insert surfaces at commit; the transaction rolls back atomically (integration-tested with a
real FK violation) and a separate transaction records the failed attempt. GPT Image 2.6 has
`cost_cents=None` → `accounting=not_applicable`, **no fabricated cost event**; usage tokens
are always kept on the row.

**Recovery paths (never call the provider):**

| Path | Trigger | Budget |
|---|---|---|
| `sweep_recoverable_jobs` | existing per-minute `monitor_system_cron` (ARQ worker) | batch 25 jobs; only due rows; skips exhausted rows; per-step cap **6** attempts (inline included) → `*_exhausted=true`, payload **kept**, `gateway.recovery.exhausted` logged |
| `POST …/generations/{id}/recover` | user/operator | one attempt per call; ignores schedule/exhaustion (the resume path after fixing storage); still never calls the provider |

The sweep also settles crashes: `provider_started` older than 15 min → `provider_unknown`
(never re-called); `prepared` older than 15 min → `provider_failed` (provably never sent);
`storage_pending` without a capture older than 15 min → `result_lost`. 15 min ≫ the executor's
worst case (≈150 s).

**Last resort (database unavailable right after a provider success):** the bytes are written
to their deterministic storage key, `gateway.provider_result.unrecorded` is logged with usage,
and the request fails with 503 — the provider is never called again.

**Observability events:** `gateway.provider_call.initiated` · `.retrying` · `.succeeded` ·
`.outcome_unknown` · `.rejected` · `.result_unusable` · `.crashed` ·
`gateway.provider_result.captured` · `.unrecorded` · `.discarded_late` ·
`gateway.storage.pending` · `.stored` · `.recovered` · `.result_lost` ·
`gateway.accounting.pending` · `.recorded` · `.recovered` · `gateway.recovery.exhausted` ·
`.swept` · `.sweep_failed` · `gateway.operation.claim_lost` · `gateway.job.status`.
None carries image bytes, base64, prompts, keys, auth headers, idempotency keys, or signed URLs
(asserted by a test).

## 8. Security and tenant isolation

* `recover_job` filters on `id + brand_id + organization_id` (same as `get_job`); cross-org and
  cross-brand attempts return 404 and change nothing **[integration-tested]**.
* The sweep enumerates candidates, then works **per job under that job's own org context** —
  no broad RLS bypass.
* The recovery payload contains only the generated image + hash + mime — no credentials,
  headers, prompts or URLs. It lives in the tenant's own row and is cleared once stored.
* No public or long-lived URL is created; images are still served only through the existing
  HMAC-signed, 1-hour media URL, and only for `succeeded` rows.
* Recover endpoint requires `content.create` (same as generate) and the studio feature gate.
* Provider error text continues through the existing `_safe_error` redaction.

## 9. Tests and actual results

### 9.1 Scenario coverage (`tests/creative/test_gateway_cs41a.py`)

| # | Scenario | Test(s) | Evidence |
|---|---|---|---|
| 1 | Normal request = one provider call | `test_01_15_…`, `test_01b_…` (claim durable + no txn during call) | unit |
| 2 | Internal retry reuses same key | `test_02_…` (never-connected, 429), `test_02b_…` | unit |
| 3 | Concurrent duplicate execution → one call | `test_03_…` (unit), `test_pg_03_…` (4 workers + mutation check) | unit + **integration** |
| 4 | Definitive pre-provider failure | `test_04_…` | unit |
| 5 | Ambiguous timeout → no second paid request | `test_05_…` (read timeout, reset after send, 500, 408, 409), `test_05b_…` (local deadline) | unit |
| 6 | Idempotency limitations represented | `test_06_…`, `test_06b_…` (key only in scope; SDK retries off only for gateway), `test_06c_…` | unit |
| 7 | Success + storage failure → recoverable | `test_07_…`, `test_pg_07_11_12_…` | unit + **integration** |
| 8 | Storage recovery without provider | `test_08_…` (provider forbidden) | unit + **integration** |
| 9 | Success + accounting failure → result kept | `test_09_10_…`, `test_pg_09_10_…` (real FK failure, atomic rollback) | unit + **integration** |
| 10 | Accounting recovery without provider | same | unit + **integration** |
| 11 | Worker restart loses nothing | `test_pg_07_11_12_…` (fresh sessions), `test_pg_11_…` (crashed in-flight → unknown) | **integration** |
| 12 | Repeated recovery → no duplicates | `test_12_…`, `test_pg_07_11_12_…` (3 sweeps: 1 object, 1 cost event) | unit + **integration** |
| 13 | Recovery tenant-scoped | `test_pg_13_14_…` (other org, other brand) | **integration** |
| 14 | Terminal jobs not reopened | `test_14_…`, `test_pg_13_14_…` | unit + **integration** |
| 15 | Success flow works | `test_01_15_…` | unit |
| 16 | Provider error behaviour | `test_16_…` (rejection, unusable+usage, secret redaction, executor crash → unknown) | unit |
| 17 | Signed URL behaviour | `test_17_…` (none while pending; payload never in API; URL after recovery) | unit |
| 18 | Cost/usage honest | `test_18_…` | unit |
| 19 | Existing gateway tests pass | `test_gateway.py`, `test_gateway_cs3.py` | unit |
| — | Observability + redaction; bounded exhaustion | `test_observability_…`, `test_recovery_exhaustion_…` | unit |

### 9.2 Actual results (all local; disposable PG 17.11 cluster, `alembic upgrade head` → `0092`, then torn down)

| Run | Result |
|---|---|
| `test_gateway_cs41a.py` without PG | 26 passed, 5 skipped (PG tests skip as designed) |
| `test_gateway_cs41a.py` with PG | **31 passed** |
| Gateway files (`cs41a` + `test_gateway` + `cs3`), 3 repeated runs | **54 passed** ×3 |
| Related suites (`creative`, `generation`, `visuals`, `observability`, `governance`, `llm`) | **658 passed, 77 skipped** |
| Full backend suite — first run | 2935 passed, **1 failed**, 85 skipped — the failure was in a new CS-4.1a test: the assertion `"b64" not in <API JSON>` matched a **random job UUID** (`8edb64ed-…`), not a payload. Fixed by asserting on the actual base64 payload and JSON keys. Not a leak. |
| Full backend suite — final | **2936 passed, 0 failed, 85 skipped** |
| Skip reasons (full suite, 85 total) | Redis-gated suites (no Redis was running for this run), the opt-in real-provider smoke test (correctly not run — no paid call), and one docker-Postgres-only test. No gateway / CS-4.1a test was skipped in the PG run. |
| Lock mutation check | real code passes; no-`FOR UPDATE` mutant **detected** |
| `ruff check` (changed files) | new code clean; remaining I001 in `router.py` / `providers/images/base.py` are **pre-existing at HEAD** |
| `ruff format` | only the rewritten `executor.py`, `service.py` and the new test file were formatted (other touched files were unformatted at HEAD; left as-is to avoid diff noise) |
| `pyright` (changed backend + test files) | **0 errors, 0 warnings** |
| `alembic check` | "No new upgrade operations detected" |
| `git diff --check` | clean |

### 9.3 Changes to existing tests (disclosed)

* `test_gateway.py` fake sessions: `refresh(self, obj)` → `refresh(self, obj, **_kwargs)` so the
  fake accepts the new `with_for_update=True` lock argument. No assertion changed.
* `test_timeout_is_retried_then_reported` → `test_timeout_is_not_retried_and_reported_unknown`:
  it previously **pinned the unsafe behaviour this milestone removes** (2 provider calls after a
  timeout). It now asserts **1** call and `GenerationOutcomeUnknownError` (still matching
  "timed out"). This is a strengthening, not a weakening.

## 10. Known limitations

1. **Exactly-once is not achieved.** OpenAI Images idempotency is unconfirmed; an `unknown`
   outcome may have billed. The image (if any) is unrecoverable by design (never re-requested).
2. **A user double-submit creates two jobs → two paid calls.** Request-level de-duplication
   needs a client idempotency key with a unique constraint — a schema change (CS-4.1b).
3. **JSONB capture cost.** Each successful image writes ≈1.1 MB into the row once, then clears
   it (WAL/TOAST churn). Exhausted captures are **retained indefinitely** until an operator acts
   (no automatic expiry — deliberately, since deleting it would lose a billed result).
4. **Late result after a 15-min stall** (`provider_started` already swept to `unknown`) is
   discarded with an error log, not recovered.
5. **Database down at the moment of success:** only the deterministic storage object and a
   structured log remain; the row later becomes `provider_unknown` and needs manual reconciliation.
6. **Local deadline 45 s:** a generation slower than 45 s becomes `unknown` (possibly billed).
   Observed real latency was 14.7–18.3 s.
7. **Still synchronous** — the request waits for the provider (CS-4.4). If the client
   disconnects mid-call, the crash path (sweep → `unknown`) applies.
8. **Automatic recovery needs the ARQ worker** (`monitor_system_cron`); without it, recovery is
   only via the endpoint.
9. **RLS-enabled path not exercised** in tests (flag off locally, as in all existing suites).
10. **Audit** is written once at request end (`partial` / `recovery_pending` for a recovering
    job) and not updated after recovery.
11. **No rate limit / quota / ledger** on the gateway route yet (CS-4.3 / CS-4.2).
12. **UI** shows the new states as raw strings with the plain-language row error and has no
    "retry saving" button (CS-4.7).
13. The visuals render path keeps its previous behaviour (SDK default retries; its own ledger) —
    intentionally untouched.

## 11. Remaining CS-4.1b dependencies (not implemented here)

* Client-supplied request idempotency key + unique index (additive migration) to dedupe
  double-submits and replay the original job.
* First-class operation columns (or generalising `provider_operations` beyond its
  `generation_jobs` FK) instead of JSONB row state.
* Moving the capture out of JSONB (e.g. a staging object prefix with lifecycle, or a bounded
  `bytea` staging table) with an explicit retention policy.
* CS-4.2 ledger/billing integration; CS-4.3 rate limit/quota; CS-4.4 background generation;
  CS-4.7 recovery UX.

## 12. Acceptance decision

**Recommended: ACCEPT CS-4.1a as a local implementation**, pending your review and a separate
commit authorization.

* Mission 1 (one request ≠ multiple paid calls): **met within the gateway** — no hidden SDK
  re-sends, no re-send of ambiguous outcomes, single claim per operation (integration-tested with
  a mutation check). Double-submit across requests remains open (CS-4.1b).
* Mission 2 (billable success never silently lost): **met** for storage and accounting failures
  and process crashes after capture; the residual cases (DB down at success, oversize payload,
  15-min stall) are **loud**, not silent.
* Mission 3 (recovery without re-generation): **met** — recovery paths never reference the
  provider (asserted by tests that make any provider call fail).

Production paid traffic remains **NOT READY** per CS-4.0 until CS-4.1b, CS-4.2 and CS-4.3 land.
