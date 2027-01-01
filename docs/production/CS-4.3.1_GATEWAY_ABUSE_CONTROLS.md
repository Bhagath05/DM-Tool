# CS-4.3.1 — Immediate Creative Gateway Abuse Controls

| | |
|---|---|
| Branch / base | `feature/creative-studio-cs3-image-mvp` @ `8062dbba287fd3756530c7f3fbfd44ee2ced62f8` |
| Status | Implemented and verified locally. Committed locally only. **Not pushed, not merged, not deployed.** |
| Scope | First CS-4.3 milestone: interim abuse controls only |

> **This milestone does NOT close the financial spend-control P0 (CS-R01).** It reduces request volume and blocks multi-model fan-out. It does **not** implement any of the following:
> - a daily image quota (the 20/day cap);
> - an organization spend ceiling;
> - reservation migration 0094;
> - provider cost accounting.
>
> **The other direct paid image paths** (Design AI-edit and campaign-builder `generate_image_asset`) **remain unsecured until CS-4.3.6.**

## 1. Original vulnerabilities

From the CS-4.3.0 audit:
1. `POST /api/v1/creative/gateway/generations` fell into the `general` per-IP scope, **300/min**, instead of the standard `gen` scope (**60/min**) used by every other AI-generation route.
2. There was **no per-user** generation limit, so IP rotation evaded the per-IP limit.
3. The limiter classifies by **path prefix only**. The gateway's history (`GET /generations`), status polling (`GET /generations/{id}`, every 2 s) and recovery share the prefix, so a naive prefix rule would throttle polling in the paid bucket.
4. `model_ids` was an unbounded list, and Compare without ids selected **every** available model, so one request could start several paid provider calls.

## 2. Existing limiter reused (no new subsystem)

- **The limiter:** `aicmo/security/rate_limit.py` `consume(session, *, key, limit)`.
  - A PostgreSQL fixed 1-minute window.
  - An atomic `INSERT … ON CONFLICT (uq_rl_key_window) DO UPDATE count+1 RETURNING count`, then commit.
  - Raises `HTTPException(429, "Too many requests. Try again in a minute.")` when over the limit.
  - **Distributed:** state lives in the `rate_limit_buckets` table, so it holds across API processes. This is verified by a test that consumes the bucket from a **separate OS process**.
- **The middleware:** `aicmo/middleware/rate_limit.py` `RateLimitMiddleware`.
  - Per-IP key `mw:{scope}:{sha256(pepper+ip)[:16]}`.
  - Client IP is the right-most trusted `X-Forwarded-For` hop (development: socket address).
  - Responds `429 {"detail", "scope"}` with **`Retry-After: 60`** (a fixed value, the window's upper bound).
  - **Fails open** on a database error. That is existing shared behaviour and is unchanged.
- **Pre-existing per-identity limits:** only the login throttle and lead capture (per IP and slug). **No per-user generation threshold existed.** The threshold was therefore a decision, made by you (§5).

## 3. POST-only matching design

- `_METHOD_SCOPE_RULES = (("POST", "/api/v1/creative/gateway/generations", "gen"),)`.
- `_classify(path, method=None)` checks these exact `(method, path)` rules first; the comparison ignores a trailing slash and the method's case. It then falls through to the **unchanged** prefix rules.
- `dispatch` now passes `request.method`. A method-less call (`_classify(path)`) behaves exactly as before.

| Request | Scope |
|---|---|
| `POST /api/v1/creative/gateway/generations` (optionally with trailing `/`) | **`gen` (60/min per IP)** |
| `GET /generations` (history), `GET /generations/{id}` (polling) | `general` (unchanged) |
| `POST /generations/{id}/recover` (never calls the provider) | `general` (unchanged) |
| `GET /models`, other methods, `…/generations-x`, `…/generations/x` | `general` (exact match, not a prefix) |
| Every pre-existing rule (content / ads / visuals / campaigns / opportunities / bundles / coach `gen`; public; general; skip paths) | **Unchanged for every method** (tested) |

**Note:** `gen` is **one bucket per IP shared by all `gen` routes**, so gateway POSTs now share the 60/min with content, ads and other generation from that IP. That is the existing standard behaviour the milestone asked for.

## 4. Per-user rate-limit key design

- **Module:** `aicmo/modules/creative/gateway/user_rate_limit.py`. It calls the existing `rate_limit.consume` in a **dedicated session** (the middleware's pattern), so it never commits or rolls back the request's transaction.
- **Key:** `gw:gen_user:{tenant.user_uuid}`. Per your decision, it is **one bucket per authenticated user across all of the user's organizations**.
  - The UUID comes from `require_permission` → `require_tenant` (server-side auth context). It is **never** taken from a header.
  - Forged `X-Forwarded-For` or other headers have no effect (tested).
  - Neither IP rotation nor extra workspaces multiply the allowance.
  - The key holds no tenant data, and counts are never exposed.
- **Response:** `429 {"detail": "Too many requests. Try again in a minute.", "scope": "gen_user"}` with `Retry-After: 60`, the same contract as the middleware's 429 (`scope` tells the two limits apart).

## 5. Threshold and rationale

- **Setting:** `Settings.gateway_user_generation_rate_limit = 10` new generations per user per minute (`config.py`), env `GATEWAY_USER_GENERATION_RATE_LIMIT`.
  - **`ge=1`:** a misconfiguration can't produce 0, which would block everything.
- **Rationale:** a gateway image takes about 15–20 s, so a person realistically starts at most 3–4 new generations a minute. 10 allows quick re-tries with new prompts while staying far below the 60/min per-IP limit. Replays and polling are **not** counted.
- **Chosen by you**, from options of 6, 10 and 20, because no platform standard existed.
- **Honest bound:** without the daily cap (CS-4.3.3), one user can still start up to 10 paid generations per minute.

## 6. Database-failure behaviour

| Component | Database unavailable | Effect for a gateway POST |
|---|---|---|
| Per-IP middleware | Fails **open**: logs `rate_limit.middleware.error`, continues (existing, shared, unchanged) | Request proceeds to the handler |
| **Per-user limiter** | Fails **closed**: `RateLimiterUnavailableError` → **503** "Image generation is temporarily unavailable. Please try again shortly." | The claim is rolled back. **No job row and no provider call** (tested for a connection failure and for an unexpected limiter error). |

**Frontend behaviour on a 503.** The frontend treats a 503 as ambiguous, so it re-sends the **same key** (1 s and 3 s backoff, as in CS-4.1b.4). That's safe, because no job exists. After exhausting the retries it shows the existing "couldn't confirm" message.

## 7. Idempotency interaction: ordering and rationale

The per-user check is an `admission` hook passed from the router into `service.submit_generation` / `run_generation`. It runs:

```
read-first key lookup → replay/409 (no charge)
plan_selection (model-count check, §8) → reject before any write (no charge)
INSERT job … ON CONFLICT DO NOTHING (0093 unique index)
  ├─ created  → admission (per-user consume)  → on ANY failure: rollback the claim, re-raise
  └─ not created (same-key race loser) → no admission (no charge) → replay
commit "T0" → provider call (no lock or transaction held across it)
```

Why this order:
- **Replays aren't charged.** They return before admission, both via the read-first path and as race losers (`created=False`). Tested: the same key ×8 sequentially gives bucket = 1; ×8 concurrently gives exactly one 201, no 429, and bucket = 1.
- **New keys are always charged**, so manipulating keys can't bypass the limit: every fresh key that creates a job consumes one unit. Keyless requests are charged too (tested).
- **A rejection leaves nothing behind.** Admission runs **before** the T0 commit and rolls the uncommitted insert back on failure. A same-key loser waiting on the unique index then proceeds and is admitted or rejected the same way.
- **No lock is held across the provider call.** The admission happens inside the short claim transaction, unchanged from CS-4.1a / 4.1b.
- **Invalid requests are never charged per user.** They are rejected before admission: 422 schema errors and 409 selection errors. The middleware still counts every POST, including invalid ones, toward the per-IP bucket; that is existing behaviour.

**Concurrency limitation (documented).** While a winning request holds its uncommitted insert, same-key losers wait on the unique index, each holding a pooled connection, and the winner's admission takes one more connection. With the default pool (10 + 20 overflow), only more than about 29 *simultaneous same-key* requests in one process could exhaust the pool. That's bounded by the 60/min IP limit and the frontend's single-flight submit. The outcome would be a pool timeout, which fails **closed** with a 503, not a hang.

## 8. Model-count enforcement

**Two server-side layers, neither relying on the frontend:**

1. **Request schema** (`gateway/schemas.py`): `model_ids: list[ModelId] | None = Field(default=None, min_length=1, max_length=MAX_MODELS_PER_REQUEST)`, where `ModelId` is a 1–100 character string. The API's standard 422 rejects:
   - `[]` ("at least 1 item");
   - two ids, **including duplicates**: no silent de-duplication or truncation;
   - `""`;
   - over-long ids.
2. **Selection** (`gateway/selection.py`): `MAX_MODELS_PER_REQUEST = 1`, read at call time. If Compare would run more than one model (for example Compare **without** ids, which selects every available model), it raises `SelectionError`, a **409**:

   > "Compare would run 2 models, but one generation can use at most 1 model right now. Choose Automatic, or Manual with a single model."

   Nothing is ever silently dropped.

**Both layers run before any job row, admission charge or provider call** (tested: 0 jobs, 0 provider calls, 0 per-user charge). The idempotency fingerprint is computed only for requests that pass validation, so it always reflects the validated request. A key used by a rejected request can then be used normally (tested).

## 9. Compare-mode behaviour

**Today (one verified model): unchanged.** Compare resolves to that one model, with the existing "Only one verified model is configured…" explanation and one provider call (tested over HTTP). The frontend still disables Compare below two verified models.

**If a second model becomes available:** Compare without ids, or with two ids, is **rejected explicitly** (409 or 422) until the limit is raised together with per-model reservation (CS-4.3.3). The two existing multi-model tests in `test_gateway.py` now raise the limit to 2 explicitly, keeping per-model semantics covered for that future.

## 10. Tests and results

**Environment.** All runs were local, on disposable clusters (since removed):
- **PostgreSQL:** **16.16** (port 5616) and **17.11** (port 5611), UTF8, migrated to `0093` with `alembic check` clean.
- **Providers:** fake provider only, **no paid calls**.

**New and changed tests:**

| File | Tests | Covers |
|---|---|---|
| `tests/security/test_gateway_rate_limit_rules.py` (**new**, DB-free) | 121 | POST → `gen` (case, trailing slash); history, poll, recover, models, other methods → `general`; exact (not prefix) matching; **every pre-existing rule unchanged × 7 methods**, plus method-less calls; exempt paths; standard limits 60 / 300 / 30 |
| `tests/creative/test_gateway.py` (+12) | 28 | Limit is 1; Compare with two paid models rejected (all-available and explicit), not truncated; single-model Compare unchanged; auto and manual pick one; schema rejects `[]`, two ids, duplicates, `""`, over 100 characters; accepts `None` and one id. Two existing multi-model tests now raise the limit to 2. |
| `tests/creative/test_gateway_api_contract.py` (+19, **real PostgreSQL**) | 35 | See the list below |
| `tests/creative/test_gateway_idempotency_service.py` (harness only) | 62 | `_client()` gets a unique client IP (so tests don't share the new per-IP bucket); `workspace(user_id=…)` lets one user hold a second org |
| `apps/web/.../gateway-image-studio.idempotency.test.tsx` (+1) | 42 | 429 shows "You're generating too quickly — please wait a minute and try again.", not the "plan limit" text; not retried |

The 19 new PostgreSQL contract tests cover:
- the default per-user limit is 10;
- the gateway POST gets 429 (`gen`, `Retry-After: 60`) on the 61st request per IP, and invalid bodies count;
- **polling and history (140 GETs) plus recover don't touch the gen bucket**;
- the **IP limit is shared across OS processes**;
- the per-user limit holds **across IPs**, and with a forged `X-Forwarded-For`;
- **per user within an org** (another member is unaffected);
- **shared across one user's orgs**;
- **no cross-tenant effect**;
- **replays not charged**;
- **concurrent new requests can't exceed the limit** (exactly `limit` × 201, rest 429, provider calls = limit);
- **concurrent same-key requests charged once**;
- **fails closed**, with two failure modes (503, 0 jobs, 0 calls);
- keyless requests are limited;
- unsafe model lists give 422, with no work and no charge, and the key stays reusable;
- **Compare that would run two paid models gives 409**, with no work and no charge;
- Compare with the single model still runs one.

**Results:**

| Command (`apps/api`, `DATABASE_URL=TEST_DATABASE_URL=postgresql+psycopg://aicmo:aicmo@127.0.0.1:<port>/aicmo`) | PG 16.16 | PG 17.11 |
|---|---|---|
| `pytest tests/creative/test_gateway_api_contract.py tests/creative/test_gateway_idempotency_service.py` ×3 back-to-back (same minute window) | 97 passed ×3 | — |
| **`pytest tests` (full backend suite, final code)** | **3187 passed, 85 skipped, 0 failed** | **3187 passed, 85 skipped, 0 failed** |

- **Backend baseline:** 3035 passed at CS-4.1b.5.1. **+152 new** = 121 + 12 + 19. The skip count is unchanged at 85, so **none of the new PostgreSQL tests skipped**.
- **Frontend (`apps/web`):**

  | Command | Result |
  |---|---|
  | `pnpm test` | **940 passed** (was 939) |
  | `pnpm typecheck` | exit 0 |
  | `pnpm lint` | exit 0; 21 pre-existing warnings, none in changed files |
  | `pnpm build` | exit 0 |
- **ruff:** **0 new findings** in every changed or new file. `router.py` keeps its 1 pre-existing finding. `test_gateway.py`'s pre-existing format hunks (lines 60 / 399 / 426) were left untouched, and only the newly added code was formatted.
- **pyright: not run.** The pinned 1.1.409 isn't cached, and running it would download it. Type safety is **unverified** by pyright.

**Mutation checks.** Each safeguard was broken once and the suites run; all 6 source files were restored with identical sha256.

| Mutation | Tests failing |
|---|---|
| M1 POST rule removed | 7 |
| M2 naive prefix rule (polling counted) | 8 |
| M3 replays charged (admission before replay lookup) | 3 |
| M4 commit before admission (orphan job on rejection) | 5 |
| M5 limiter fails open | 2 |
| M6 per-org instead of per-user key | 8 |
| M7 Compare fan-out check removed | 4 |
| M8 schema bound removed | 6 |

## 11. Exact files modified

**Application:**
- `apps/api/aicmo/middleware/rate_limit.py`: method-aware exact rule plus `dispatch` passes the method.
- `apps/api/aicmo/config.py`: `gateway_user_generation_rate_limit` (10, `ge=1`).
- `apps/api/aicmo/modules/creative/gateway/user_rate_limit.py` (**new**): per-user limiter over `rate_limit.consume`.
- `apps/api/aicmo/modules/creative/gateway/router.py`: admission hook; 429 / 503 mapping; OpenAPI 429 / 503.
- `apps/api/aicmo/modules/creative/gateway/service.py`: `Admission` hook, `_admit_or_rollback`, in both `submit_generation` (keyed: only when `created`) and `run_generation` (keyless).
- `apps/api/aicmo/modules/creative/gateway/selection.py`: `MAX_MODELS_PER_REQUEST = 1`; explicit Compare rejection.
- `apps/api/aicmo/modules/creative/gateway/schemas.py`: bounded `model_ids`.
- `apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx`: the 429 copy (one line).

**Tests:**
- `apps/api/tests/security/test_gateway_rate_limit_rules.py` (**new**)
- `apps/api/tests/creative/test_gateway.py`
- `apps/api/tests/creative/test_gateway_api_contract.py`
- `apps/api/tests/creative/test_gateway_idempotency_service.py` (harness)
- `apps/web/src/app/(app)/studio/_components/gateway-image-studio.idempotency.test.tsx`

**Docs:** this report.

**Not touched:**
- migrations (no 0094);
- provider integrations;
- billing, quota or reservation code;
- other products' routes;
- `.github/workflows/security.yml`;
- `.claude/launch.json` and every earlier report.

## 12. CI coverage

**No workflow change is needed.** Every new test runs in the existing `tenant-invariants` PG 16 selection:
- `tests/security` is a listed directory, so the new file is included automatically.
- `tests/creative/test_gateway.py` and `tests/creative/test_gateway_api_contract.py` are listed files.

The contract module is also in the skip guard's `REQUIRED` set, so a silently skipped abuse-control test fails the job.

**GitHub Actions has NOT run this change.** CI verification is pending a push or PR to `main` / `develop`.

## 13. Remaining limitations

- **Not implemented (CS-4.3.2 / 4.3.3):** daily image quota (20/day), organization spend ceiling, reservation migration **0094**, atomic quota reservation.
- **Not implemented (CS-4.4):** actual provider cost accounting; the live model still records no money cost.
- **Unsecured until CS-4.3.6:** Design AI-edit and campaign-builder image generation (`creative/design/service.py::generate_image_asset`). They have no cap and use the SDK's default retries.
- **The per-IP middleware still fails open** when PostgreSQL is down (shared behaviour, unchanged). The gateway POST stays closed because the per-user check fails closed.
- **`Retry-After` is the fixed 60 s** of the existing convention: an upper bound, not the exact time left in the window.
- **A rejected request still increments its bucket.** That's existing fixed-window semantics.
- **Shared `gen` bucket:** heavy use of other generation routes from one IP reduces that IP's gateway allowance.
- **Trusted proxy hops on Render are unverified**, which affects only the per-IP limit. The per-user limit doesn't depend on the IP.
- **Pool exhaustion** under extreme simultaneous same-key traffic fails closed (§7).
- **The 503 path ends in the frontend's generic "couldn't confirm" message** after its same-key retries. It's safe, but not specific.
- **pyright and GitHub Actions are unverified** (§10, §12).
