# CS-4.1b.5.1 — Creative Studio Reliability Corrective Fixes

| | |
|---|---|
| Branch | `feature/creative-studio-cs3-image-mvp` |
| Parent commit | `b3bc6db93a5f4d872dc5d670b3cafa03edd60b8d` |
| Scope | The four CS-4.1b.5 audit findings F1–F4 only |
| Date | 2026-12-25 |
| Status | Implemented and verified locally. Committed locally only. **Not pushed, not merged, not deployed.** |

The labels below mean:
- **Implemented**: the code changed.
- **Tested**: an automated test exercises it and fails without the fix (mutation-checked).
- **Verified**: observed working in a real runtime (a real browser or real uvicorn).
- **Unverified**: not observed, and stated as such.

---

## 1. F1 — CORS did not expose the polling headers (High)

**Problem.** The web app (Vercel) calls the API (Render) cross-origin. Browsers only let JavaScript read the CORS-safelisted response headers, plus any headers the server lists in `Access-Control-Expose-Headers`. CS-4.1b.3 added `Location` and `Retry-After` to the 202 "already running" replay, but the API's `CORSMiddleware` had no `expose_headers`. As a result:
- In production, `response.headers.get("Location")` and `get("Retry-After")` returned `null` in the browser.
- The client fell back to the canonical job URL and the default interval.
- CS-4.1b.5's real-uvicorn harness confirmed the header was missing (12/13 checks; this was the one failure).

**Correction.** `apps/api/aicmo/main.py` now has exactly one added kwarg:

```python
expose_headers=["Location", "Retry-After"],
```

`allow_origins`, `allow_origin_regex`, `allow_credentials=True`, `allow_methods=["*"]` and `allow_headers=["*"]` are unchanged.

**Tests.**
- `tests/test_cors.py` previously tested only a *replica* app, so it could not detect changes to the real middleware.
  - The replica now mirrors the new kwarg.
  - Four tests now run against the **real** `aicmo.main.app`:
    - The allowed origin (`http://localhost:3000`) receives `Access-Control-Expose-Headers` ⊇ {Location, Retry-After}, plus Allow-Origin and Allow-Credentials.
    - A Vercel regex origin receives the same.
    - Disallowed origins still get **no** `Access-Control-Allow-Origin`.
    - The preflight (methods, `Idempotency-Key` / `X-Organization-Id` request headers, credentials) is unchanged.
- `tests/creative/test_gateway_api_contract.py::test_running_replay_exposes_polling_headers_to_the_browser` is PG-backed. It sends a **real 202 replay** with an `Origin` header and asserts that the 202 itself carries Allow-Origin, the expose header, `Location`, and `Retry-After: 2`.
- **Mutation check:** removing the kwarg makes 3 of these tests fail (the two real-app expose tests and the PG 202 test). Restoring it gives an identical sha256.

**Real-browser verification (performed).** This was run in Claude's built-in (Chromium-based) browser pane, against the real app under real uvicorn on a disposable PG 17.11 database.
- **Harness:**
  - The only seams were an auth dependency override and a fake, slow, no-cost provider.
  - A probe page served from the allowed origin `http://localhost:3000` sent two same-key POSTs to the API on `http://127.0.0.1:8765`, then read the 202 headers from JavaScript.
- **Negative control:** a second server on `:8766` was started from HEAD's `main.py` (no `expose_headers`). It was imported, then the working-tree file was restored, sha256-verified.
- **Observed:**

| Server | Real preflight | Replay status | JS reads `Location` | JS reads `Retry-After` | Poll via `Location` |
|---|---|---|---|---|---|
| Fixed (working tree) | `OPTIONS` → 200 | 202, `replayed=true`, `running` | `/api/v1/creative/gateway/generations/<id>` (same job) | `"2"` | 200, same job |
| Control (HEAD) | `OPTIONS` → 200 | 202, `replayed=true`, `running` | `null` | `null` | not possible |

- The fake provider recorded exactly one `provider_started` per probe, despite two POSTs with the same key.
- **Not verified:** the deployed Vercel→Render pair. That needs a deploy, which is out of scope.

**Observed side detail (pre-existing behaviour, not a regression).**
- Starlette attaches its static "simple" headers to every response carrying an `Origin` header, even when that origin is disallowed. That already included `Access-Control-Allow-Credentials` before F1 and now includes `Access-Control-Expose-Headers` too.
- It sends `Access-Control-Allow-Origin` only for allowed origins. Without that header the browser rejects the whole response, so a disallowed origin can read nothing.
- The test asserts exactly this.

## 2. F2 — Completion messages contradicted the job's status (High)

**Problem.**
- `startPolling` showed "Your image is ready…" for **every** settled poll outcome, including `failed`, `outcome_unknown` and `recovering`.
- A settled replay showed "…showing the existing result — you weren't charged twice" whatever the status.
- Failed rows displayed `r.error`, which for `provider_failed` is the provider's sanitized message (raw provider text).
- CS-4.1b.5's notice probe reproduced this for failed, outcome_unknown and recovering.

**Correction.**
- Every job-state notice now comes from the job's **actual** status, via `jobNotice(status, { replayed })` in the new central module.
- Success wording appears only for `succeeded`, and for `partial` ("Some of your images are ready; the others couldn't be created.").
- The two hard-coded "ready" and "charged twice" strings were deleted.
- The replay note is status-neutral: "This was already requested, so nothing new was generated or charged." It is appended to the status message and never implies success.
- HTTP 200 or 201, or a job merely existing, no longer implies anything.
- Result rows show a fixed plain-language label and message per phase. Raw `r.error` is no longer rendered anywhere. The internal phase is kept as `data-phase`.
- The image preview, "Open full size", model, provider, size, time, cost and tokens are unchanged for stored images.
- Request-level transient messages are unchanged: retrying, reconnecting, checking, unconfirmed (with "Check again"), paused, lost, and key reused.

**Mapping of your semantic examples to the real repository values:**

| Your example | Real value (level) | Message shown |
|---|---|---|
| succeeded | `succeeded` (job) | "Your image is ready." |
| running | `running` (job) | "Your image is being generated." |
| failed | `failed` (job) | "Your image couldn't be generated. You can try again." |
| outcome_unknown | `outcome_unknown` (job) | "We couldn't confirm the generation outcome. We won't retry automatically, so check your generation history before trying again." |
| recovering | `recovering` (job) | "We're working to recover your generated image. It won't be generated again." |
| storage_pending | `storage_pending` (row **phase**; row status `pending`) | "This image was created and is being saved." |
| provider_failed | `provider_failed` (row phase) | "Generation failed. This image couldn't be generated." |
| provider_unknown | `provider_unknown` (row phase; row status `unknown`) | "Provider outcome uncertain. We couldn't confirm whether this image was created. It won't be retried automatically." |

`storage_pending`, `provider_failed` and `provider_unknown` are **result-row phases**, not job statuses. At the job level they surface as `recovering`, `failed`/`partial`, and `outcome_unknown` (from `derive_job_status`). Each level is therefore mapped separately.

## 3. F3 — Polling stopped on `recovering` (High)

**Problem.** `pollUntilSettled` returned "settled" for any status other than `running`. `recovering` is **non-terminal**:
- The backend sweep and `_recover` act on `running` and `recovering`.
- `TERMINAL_JOB_STATUSES` = {succeeded, partial, failed, outcome_unknown}.

So the UI stopped watching a job that could still succeed, and announced it as ready. In addition, a fresh 201/200 response with `recovering` was "settled" without any monitoring.

**State machine (backend, unchanged; client now follows it):**

```
             ┌──────────────┐  provider ok, storage/accounting pending   ┌──────────────┐
   POST ───► │   running    │ ─────────────────────────────────────────► │  recovering  │
             └──────┬───────┘                                            └──────┬───────┘
                    │ all stored / some / failed / provider_unknown             │ recovered / lost / failed
                    ▼                                                           ▼
     ┌─────────────────────────────────────────────────────────────────────────────────────┐
     │ TERMINAL: succeeded · partial · failed · outcome_unknown   (never reopened: _finalize) │
     └─────────────────────────────────────────────────────────────────────────────────────┘
   Client: monitor while NOT terminal (running, recovering, or any unknown future value);
           stop on terminal, on authorization loss (401/403/404), on unmount, or at the window.
```

**Correction.**

- **`lib/gateway-generation.ts` `pollUntilSettled`:**
  - It returns `settled` only when `isTerminalJobStatus(status)` is true.
  - Every non-terminal job it sees goes to a new optional `onUpdate(job)` callback.
  - Unchanged: the 3-minute `POLL_WINDOW_MS`, Retry-After parsing (clamped 1–30 s, default 2 s), tolerance of transient errors, `lost` on 401/403/404, abort/cancel, and GET-only behaviour.
- **Component:**
  - `runAttempt` monitors whenever the response is 202 **or** the status is not terminal. That includes a 201/200 `recovering` response, which uses the canonical job URL and the default interval because there is no `Location`.
  - `onUpdate` shows the recovering job card and recovery message while monitoring continues.
  - Running-only transient text ("Checking on your image…") no longer overwrites a recovery message.
- **Window expiry:**
  - The phase becomes `paused`, with a **non-failure** message ("Status checks paused. We're still working to recover your generated image — check again in a little while.").
  - The job id, location, interval, replay flag and last status are kept in `pendingPollRef`.
  - "Check status" resumes the **same** job, GET only.
- **Preserved:**
  - One loop per job (`pollRef` guard), and cleanup on unmount (lifecycle abort).
  - The Generate button is disabled while checking.
  - No resubmission, and no new key, during monitoring.

**Tests.** All required scenarios are covered. Each named test lives in `gateway-generation.test.ts` (unit), `gateway-image-studio.idempotency.test.tsx` (component), or both.

| Required scenario | Coverage |
|---|---|
| running → recovering → succeeded | unit (sequence, `onUpdate` sees both non-terminal states); component (recovery message + "Recovering" badge + "being saved" row mid-flight, Generate disabled, then image + "Completed"; GETs hit `Location`; 1 submit) |
| running → recovering → failed | unit; component (ends "couldn't be generated", "Failed", never "ready") |
| storage_pending → succeeded | component: a **new** 201 `recovering` job (row `storage_pending`) is monitored via the canonical URL with the 2 s default until it succeeds |
| timeout during recovery | unit (90 checks = unchanged 3-min window / 2 s → `paused`); component (non-failure paused message, card kept, no failure text) |
| manual resume during recovery | component ("Check status" resumes the SAME job → succeeds; 1 submit) |
| terminal failure stops polling | unit (`it.each` over all 4 terminal statuses → 1 check); component (no further checks, no "Check status") |
| authorization loss stops polling | unit (401/403/404 after a recovering check → `lost`); component (403 → "can't check on this image any more", no resubmit) |
| no duplicate polling loop | component (two same-frame "Check status" clicks during recovery → one in-flight GET) |
| no new submission during recovery | component (Generate disabled; a forced click is ignored; exactly one submit, one key) |
| unknown future status | unit + component (treated as non-terminal → monitored; never "settled", never success) |

## 4. F4 — Central, friendly status mapping (Medium)

**New module:** `apps/web/src/lib/gateway-status.ts`. It is the single source of truth for labels, messages, tones and the terminal, successful and has-image classification. These are built from the backend's actual constants.

The component takes every status presentation from this module. The "is the provider still generating?" check is the helper `isGeneratingJobStatus`.

**One raw comparison remains** (found in the final review): `lastStatus === "recovering"` in the component's paused branch. It chooses between two request-level *paused* wordings (`MSG.pausedRecovering` vs `MSG.paused`). It doesn't present a status, decide terminality, or show success, and component tests cover it. It was left as-is so the approved, tested code isn't changed at commit time; see FF-6.

| Job status | Label | Tone | Terminal | Successful |
|---|---|---|---|---|
| `running` | Generating | info | no | no |
| `recovering` | Recovering | warning | **no** | no |
| `succeeded` | Completed | success | yes | yes |
| `partial` | Partly completed | warning | yes | yes |
| `failed` | Failed | danger | yes | no |
| `outcome_unknown` | Status uncertain | warning | yes | no |
| *anything else* | Status unavailable | neutral | **no** | **no** |

| Row phase (→ public row status fallback) | Label | Has image |
|---|---|---|
| `prepared`, `provider_started` (`running`) | Generating | no |
| `storage_pending` (`pending`) | Saving image | no |
| `stored` (`succeeded`) | Completed | yes |
| `provider_failed` (`failed`) | Generation failed | no |
| `result_unusable` | Generation failed | no |
| `result_lost` | Image not saved | no |
| `provider_unknown` (`unknown`) | Provider outcome uncertain | no |
| *anything else* | Status unavailable (neutral) | no |

**Details.**
- **Exported API:** `presentJobStatus`, `presentResult`, `isTerminalJobStatus`, `isGeneratingJobStatus`, `jobNotice`, `REPLAY_NOTE`, and the tone-to-class maps `TONE_BADGE_CLASS` / `TONE_PANEL_CLASS`. Badge colour derives from the same tone as the message, so the two can't drift apart.
- **Lookup safety:** lookups use `hasOwnProperty`, so `constructor`, `__proto__` and `toString` hit the neutral fallback (tested).
- **Diagnostics:** the internal values stay in the DOM: `data-status` on the job badge and history items, and `data-phase` on rows. The job badge and the history list both show the friendly label.
- **`partial`:** you gave no label for it. I used "Partly completed" (a terminal partial success, reachable in Compare mode).
- **`pending`:** this is the DB `server_default` and is never written by code, so it deliberately falls back to neutral.
- **Type change:** `GatewayModelResult` in `lib/api.ts` gained the optional `phase` / `accounting` fields. The backend has returned them since CS-4.1a; this is a types-only change.

**Tests:** `gateway-status.test.ts`, 33 tests.
- Every backend job status, phase and row status has its own non-fallback entry.
- Terminal classification equals `TERMINAL_JOB_STATUSES` exactly, and `isGeneratingJobStatus` is true only for `running`.
- Only `succeeded`/`partial` are successful. Non-success labels and messages never use success words, and never use the success tone.
- The unknown fallback (7 values, including prototype keys) is neutral, non-terminal, non-success and never claims an image.
- Row messages are fixed plain language, with no error, SQL or provider tokens.
- The replay note is status-neutral.
- Every tone has badge and panel classes, and badge tone agrees with the message.

## 5. Exact files changed

Modified (tracked):
1. `apps/api/aicmo/main.py` — F1, +4 lines (one kwarg plus a comment).
2. `apps/api/tests/test_cors.py` — F1: replica mirror and 4 real-app tests.
3. `apps/api/tests/creative/test_gateway_api_contract.py` — F1: 1 PG-backed real-202 CORS test.
4. `apps/web/src/lib/gateway-generation.ts` — F3: terminal check plus `onUpdate`.
5. `apps/web/src/lib/gateway-generation.test.ts` — F3: corrected the old "recovering is settled" test and added 8 tests.
6. `apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx` — F2/F3/F4.
7. `apps/web/src/app/(app)/studio/_components/gateway-image-studio.idempotency.test.tsx` — F2/F3/F4: 2 assertions updated to the truthful wording, plus 19 tests.
8. `apps/web/src/lib/api.ts` — F4: optional `phase` / `accounting` on `GatewayModelResult` (types only).

New (untracked):

9. `apps/web/src/lib/gateway-status.ts` — F4 central mapping.
10. `apps/web/src/lib/gateway-status.test.ts` — F4 tests.
11. `docs/production/CS-4.1b.5.1_CORRECTIVE_RELIABILITY_FIXES.md` — this report.

**Not touched:**
- Migration 0093, and all of `alembic/`.
- `aicmo/modules/creative/**` (service, router, executor, key and fingerprint logic) and `aicmo/providers/**`.
- `.github/**`.
- `.claude/launch.json`. Its pre-existing modification is dated 2026-12-16 and is unchanged.
- All earlier untracked reports.

`git diff --name-only HEAD -- apps/api/alembic apps/api/aicmo/modules/creative apps/api/aicmo/providers .github` returns nothing.

## 6. Test commands and results

Backend (`apps/api`). Commands were run as `DATABASE_URL=TEST_DATABASE_URL=postgresql+psycopg://aicmo:aicmo@127.0.0.1:<port>/aicmo ./.venv/bin/python -m pytest -p no:cacheprovider -o addopts="" -q --no-header <target>`.

| Target | PG 16.16 (:5616) | PG 17.11 (:5611) |
|---|---|---|
| `alembic upgrade head` / `alembic current` / `alembic check` | exit 0 / `0093_creative_job_idempotency (head)` / no new operations | same |
| `tests/test_cors.py` + `tests/creative/test_gateway_api_contract.py` | 23 passed | 23 passed |
| `tests/creative` (all: contract 16, idempotency service 62, index 17, CS-4.1a recovery 31, gateway 16, cs3 7, …) | 320 passed | 320 passed |
| **`tests` (full suite)** | **3035 passed, 0 failed, 85 skipped** (baseline 3030; +5 new) | **3035 passed, 0 failed, 85 skipped** |
| CORS mutation (no `expose_headers`) | 3 failed (as intended), restored with identical sha256 | — |

**Lint and type checks.**
- **`ruff check`:** the repo has 1,968 pre-existing findings. Scoped to the changed files and compared with HEAD:
  - `main.py` has 5 both before and after (RUF100 ×3, B008, E402; all pre-existing).
  - Both test files are 0 → 0.
  - `ruff format --check main.py` reports "would reformat" at HEAD too, in a hunk outside the edited lines.
- **`pyright`: the pinned version 1.1.409 was NOT run and remains UNVERIFIED.** A different version, 1.1.414, was run as a substitute comparison only. **It is not equivalent to the pinned-version check.** See §8.
  - 1.1.414 showed **28 existing errors before the change and the same 28 after**, all in `aicmo/main.py` and identical at HEAD. Both test files have 0.
  - **No new pyright errors were found by that comparison.** That says nothing about what 1.1.409 would report.

Frontend (`apps/web`):

| Command | Result |
|---|---|
| `pnpm test` | exit 0 — **934 passed** / 84 files (baseline 874; +60 new) |
| `pnpm typecheck` | exit 0 |
| `pnpm lint` | exit 0 — 0 errors, 21 pre-existing warnings, none in changed files |
| `pnpm build` | exit 0 — compiled successfully (`/studio`, `/studio/image` built) |

**Per-file test counts:**
- `gateway-status.test.ts`: 33 (new).
- `gateway-generation.test.ts`: 43 (was 35).
- `api.gateway.test.ts`: 29 (unchanged).
- `gateway-image-studio.idempotency.test.tsx`: 38 (was 19).
- `gateway-image-studio.test.tsx`: 5 (unchanged).

**Frontend mutation battery.** Each original defect was reintroduced, the suites run, and the files restored. Final sha256 is identical for all 3 files.
- M1, poll stops on non-running: 14 tests fail.
- M2, always "ready": 15 fail.
- M3, 201 recovering is settled: 5 fail.
- M4, unknown status becomes "Completed": 7 fail.
- M5, raw status in the badge: 11 fail.
- M6, raw provider error in rows: 2 fail.

## 7. PostgreSQL versions actually tested

- **PostgreSQL 16.16 (Homebrew)** and **PostgreSQL 17.11 (Homebrew)**, as disposable local clusters.
  - Setup: `initdb -U aicmo --auth=trust`, bound to 127.0.0.1, UTF8 / C locale, ports 5616 and 5611.
  - Both clusters were **stopped and deleted** after the runs.
- The browser harness used a separate throwaway database (`aicmo_e2e`) on the PG 17 cluster, deleted along with that cluster.
- No production or shared database was contacted.

## 8. Remaining limitations and environment notes

1. **Unapproved download (my error, disclosed).**
   - I ran pyright with `PYRIGHT_PYTHON_FORCE_VERSION=latest`. The pyright-python wrapper then ran `npm install pyright@1.1.414` (2 packages) into `~/.cache/pyright-python/1.1.414`, without your permission.
   - I didn't run the wrapper again (that could download again). The comparison above ran that already-present copy directly with `node`, with no network.
   - It is outside the repo and affects nothing in it. To remove it: `rm -rf ~/.cache/pyright-python/1.1.414`.
2. **Pinned pyright 1.1.409: unverified.**
   - The venv pins pyright **1.1.409**, whose npm package isn't cached. Running it would download it, so it was not run.
   - No other pyright version was downloaded, and the pinned version was not changed.
   - The only pyright evidence comes from 1.1.414: 28 existing errors before and after, no new errors identified. That is a different version, not a substitute for the pinned check.
   - The 28 `main.py` errors come from the newer version and pre-date this change.
3. **Deployed CORS not verified.** Real-browser behaviour was verified locally (localhost:3000 → 127.0.0.1). The deployed Vercel→Render path is only verified after a deploy.
4. **Monitoring is bounded by design.**
   - After 3 minutes the client pauses, and resuming is manual ("Check status").
   - A page refresh while paused loses the job id client-side. Refresh recovery is out of scope; the job still lands in history.
5. **`outcome_unknown` follow-up.**
   - After this terminal status, pressing Generate starts a **new** request with a new key, as the key-lifecycle rules require. That could produce a second billed generation.
   - The message therefore tells users to check their history first.
   - Server-side duplicate suppression across keys stays out of scope.
6. **The raw provider error is still in the API response.**
   - The UI no longer renders `r.error`, but `GET`/`POST` still return the sanitized provider text, visible in devtools.
   - Changing the API contract was out of scope.
7. **`partial` wording is my choice.** You didn't specify it; it is used only in Compare mode, which is out of scope here.
8. **Earlier CS-4.1b.5 findings are unchanged.** `tests/creative` is still outside CI's `tenant-invariants` allow-list. CI changes were out of scope.
9. **Provider isolation.**
   - The tests added here and the creative suites never reach a real provider: `generate_image` or `OpenAIImageGenProvider` is replaced with fake or scripted providers.
   - The browser harness used a fake provider with a dummy key string.
   - The rest of the full suite is the same pre-existing suite run in prior milestones. I did not separately audit all 3,035 tests for network use.

## 9. Guarantees preserved

- **Keys.** Random keys, the same key on retry, and a new key for a new request: `attemptFor` and `submitAttempt` are unchanged. The `api.gateway` (29) and key-lifecycle tests are green, and the new tests assert one key and one submit throughout monitoring.
- **Server-side idempotency.** Atomic claim, the unique partial index, read-only replay, and one provider call per scoped logical request are all unchanged. The index (17), service (62) and contract (16) suites pass on PG 16 and PG 17. In the browser, two same-key POSTs gave one `provider_started`.
- **Isolation.** Tenant/brand isolation and authorization: no backend authorization code changed. The cross-tenant service and contract tests are green, and the full suite passes on both versions.
- **Recovery and polling bounds.**
  - CS-4.1a recovery and the sweep are untouched (31 recovery tests green).
  - The client now *follows* recovery instead of cutting it short.
  - Bounded retries (3 attempts, 1 s / 3 s) and the 150 s submit timeout are unchanged.
  - Poll-URL validation (`resolveGatewayPollPath`) and the 3-minute window are unchanged.
- **Unmodified.** The key format, fingerprint algorithm, migration 0093 and provider execution path are all unmodified, as the path diff in §5 shows.
- **No outward actions.** No paid provider calls, production connections, pushes, merges, deploys or production migrations. The only commit is the single local CS-4.1b.5.1 commit containing this report. Protected branches are unchanged (`main` c3aa58e, `release/p0-7-integration` fe35799, `feature/evidence-grounded-coach` bb749bd, `fix/poster-hero-aspect-ratio` 9237020), and PR #2 / PR #3 were not touched.

## 10. Future findings (documented, not acted on)

- **FF-1:** Return a stable, plain-language `error_code` per row from the API, and stop returning raw provider text in `error`. This would let the UI keep diagnostics without exposing provider text even in devtools. (API contract change.)
- **FF-2:** Persist the pending job id, for example in session storage, so a refresh during `paused` or `recovering` can resume monitoring. This is the deferred refresh recovery.
- **FF-3:** Add `tests/creative` and `tests/test_cors.py` to CI's `tenant-invariants` PG job (carried over from CS-4.1b.5).
- **FF-4:** Install or cache the pinned pyright 1.1.409 for reproducible type checks, and decide whether to fix the `main.py` errors newer pyright reports at the `FastAPI(...)` constructor.
- **FF-5:** After deploy, run the same browser probe against Vercel→Render to verify the exposed headers in production.
- **FF-6:** Move the remaining `lastStatus === "recovering"` paused-wording choice in `gateway-image-studio.tsx` into `gateway-status.ts`, for example as a per-status paused message. This is cosmetic, with no behaviour change.
