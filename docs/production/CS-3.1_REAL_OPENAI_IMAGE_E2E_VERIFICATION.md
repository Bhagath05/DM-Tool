# CS-3.1 — Real OpenAI Image Generation E2E Verification

**Project:** DM Tool — Autonomous Growth Operating System
**Milestone:** CS-3.1 (verification only; no feature work, no merge/deploy/migration)
**Date:** 2026-12-17
**Branch:** `feature/creative-studio-cs3-image-mvp` @ `43f8a8a`
**Reference:** `docs/production/CS-3_IMAGE_MVP_IMPLEMENTATION_REPORT.md`

**Evidence tags:** **[EXECUTED]** done this session · **[DB]** verified in the local database · **[LOG]** server log · **[BROWSER]** live UI · **[BLOCKED]** external dependency.

---

## 1. Final verdict

# ⚠️ PARTIALLY ACCEPTED

**The real-provider integration and the failure path are VERIFIED end-to-end against live OpenAI.** The request reaches the real OpenAI API, the gateway handles the provider response correctly, the job lifecycle is accurate, no false success is produced, no cost is recorded on failure, and the record is tenant-scoped and appears in history.

**The success path (actual image + storage + signed-URL retrieval + cost-on-success) is BLOCKED — by the OpenAI account, not by DM Tool.** The one authorized paid attempt was **rejected by OpenAI with `400 — "The model 'gpt-image-1' does not exist" (invalid_value)`**, i.e. the configured OpenAI organization does not have access to `gpt-image-1` (OpenAI gates that model behind organization verification). The adapter is correctly pinned to `gpt-image-1`, and the constraints forbid changing the model/provider, so this cannot be worked around in this milestone.

**Paid, successful generations made: 0 of the 2 authorized.** One real API request was sent and **rejected** before any image was generated (rejected image requests are not billed). No second call was made, per the rule that Test 5 proceeds only if Test 1 succeeds.

---

## 2. Environment verification (preflight) — [EXECUTED]

All preflight conditions passed **before** any paid call:

| # | Check | Result |
|---|---|---|
| 1 | Branch | `feature/creative-studio-cs3-image-mvp` ✅ |
| 2 | HEAD | `43f8a8a` (reported CS-3 commit) ✅ |
| 3 | main / release / PRs | `main` `c3aa58e`, `release` `fe35799`, `feature` `bb749bd` — untouched; PR #2 & PR #3 untouched ✅ |
| 4 | Backend DB non-production | `DATABASE_URL` host = **localhost**, db `aicmo`, disposable PG :5601, revision **`0092`** ✅ |
| 5 | `OPENAI_API_KEY` configured | **present in `.env`** (loaded via `env_file=(".env","../../.env")`); **value never read, printed, logged or committed** ✅ |
| 6 | OpenAI adapter + registry | `gpt-image-1` is the only `verified`+configured image model; adapter `OpenAIImageGenProvider` → `POST /v1/images/generations` ✅ |
| 7 | Storage backend non-production | `MEDIA_BACKEND` = **local** (default), `API_ENV=development` → local disk writable ✅ |
| 8 | Gateway enabled | `STUDIO_ENABLED=true`; gateway routes serve (401 unauth, 200 authed) ✅ |
| 9 | Test quota | demo org on `early_access` (unlimited); generation permitted ✅ |
| 10 | Starting counters | **`creative_generation_job=0`, `creative_cost_event=0`, cost_sum=0** (clean baseline) ✅ |

The running API was restarted onto the current CS-3 code (same non-production env) so the new signed-URL + history behavior would be exercised; verified the new `GET /creative/gateway/generations` endpoint is live (401 unauth, not 404). No migration was run (DB already at `0092`).

---

## 3. Number of paid calls made

- **Real OpenAI API requests sent: 1.**
- **Successful (billable) image generations: 0** — the single request was rejected (`400 invalid_value`) before any image was produced; rejected image requests incur no charge.
- **Second paid call: not made** (Test 1 did not succeed → Test 5 correctly skipped). The 2-call authorization was not exhausted.

---

## 4. Provider / model used

- Provider: **OpenAI** (`https://api.openai.com/v1/images/generations`) [LOG].
- Model requested: **`gpt-image-1`** (the existing, verified gateway adapter — unchanged).
- Provider response: **`400 Bad Request — {'error':{'message':"The model 'gpt-image-1' does not exist", 'type':'image_generation_user_error', 'param':'model', 'code':'invalid_value'}}`**. `gpt-image-1` is a real OpenAI model; "does not exist" for `invalid_value` here means **the configured organization lacks access** (OpenAI requires org verification to enable `gpt-image-1`).

---

## 5. Job lifecycle evidence — [DB]/[LOG]/[BROWSER]

- **Request reached the gateway:** `POST /api/v1/creative/gateway/generations → 201 Created` [LOG].
- **Verified model selected:** UI explanation "Auto selected OpenAI Images (gpt-image-1) because it is the only verified model that supports this request." [BROWSER].
- **Real provider call:** `httpx: POST https://api.openai.com/v1/images/generations "HTTP/1.1 400 Bad Request"` [LOG].
- **Correct lifecycle:** job persisted with `status=failed`, `mode=auto`, `task=image.generate`, `attempt_count=1`, and the provider error stored in `error_message` [DB].
- **No false success:** the UI shows a red "failed" badge + the exact provider error; the job is `failed`, never `succeeded` [BROWSER].
- **Provider errors handled:** the 400 did not cause a 500; the gateway returned a well-formed job with the error [LOG].

---

## 6. Storage & signed-URL verification — [BLOCKED]

No image was produced, so no asset was stored and no signed URL was generated for a real asset. Therefore the live storage upload / signed-URL retrieval / expiry / cross-session retrieval checks could **not** be exercised end-to-end.

Covered by implementation + unit tests (CS-3), but not by a live asset this run:
- `image_url` is signed at read time from `(storage_backend, storage_key)` for **succeeded** results only; failed results get no URL (unit-tested); signing failures degrade to no-preview, never a 500 (unit-tested).
- Storage is private-by-default with short-lived signed URLs, S3/R2-capable, and fails loudly in production on `local` (inspected).

**Remains BLOCKED on a successful generation (see §1).**

---

## 7. Actual usage & cost evidence — [DB]

- **`creative_cost_event` = 0 rows, 0 cents** after the attempt — a **failed** call records **no cost** (cost is only recorded when the provider returns a successful result with `cost_cents`).
- **No client-supplied cost is trusted:** cost is written server-side from the provider/gateway result; the client sends only the prompt + model choice. The UI shows the registry **estimate** ("about $0.04") separately from any **actual** cost.
- **No duplicate usage/cost:** exactly 1 job row, 0 cost rows; the single in-flight submission (button disabled while running) prevented duplicates.

---

## 8. Tenant-isolation results — [DB]/[EXECUTED]

- The job row carries a non-null `organization_id` and `brand_id` (server-derived) [DB].
- `get_job` and `list_jobs` filter by **both** `organization_id` and `brand_id`; the CS-3 unit test asserts the history query is tenant-scoped and the limit is clamped [EXECUTED].
- Cross-tenant *asset* access could not be exercised live (no asset produced); the query-level isolation is unit-verified. **No cross-tenant leak is possible from the history/read path** (filters are server-side, not client-controlled).

---

## 9. Failure-handling results — [EXECUTED]/[LOG]

Verified **without** extra paid calls:
- **Real provider failure** (this run): `400 invalid_value` → job `failed`, honest error surfaced, no cost, no false success, appears in history as "failed" [LOG]/[DB]/[BROWSER].
- **Invalid / unavailable model → rejected** before the provider (SelectionError → 409) — pinned by `test_manual_rejects_unavailable_model` (no paid call).
- **Unsupported aspect ratio → rejected** — `test_unsupported_aspect_is_rejected` (no paid call).
- **Empty prompt → 422** (`GenerateRequest.prompt` min_length=1).
- **Missing storage config fails safely** — `LocalDiskBackend` raises `MediaPersistenceUnavailable` loudly in production rather than silently losing assets (inspected).
- **Provider failure does not create a falsely successful job** — confirmed live (status `failed`).
- **Duplicate-submission protection** — single in-flight submit; 1 job row for 1 submission.
- **Retry does not duplicate completed usage** — the executor's bounded retry is in-request; 0 cost rows recorded for the failed attempt.

No failure was deliberately triggered with an additional paid call.

---

## 10. Remaining blockers

1. **OpenAI account lacks `gpt-image-1` access (primary blocker).** The configured OpenAI organization returns `400 — model does not exist` for `gpt-image-1`. **Remediation (user/ops, outside this milestone):** enable `gpt-image-1` on the OpenAI organization (complete OpenAI's organization verification), or provide a key for an org that already has `gpt-image-1` access. Then the success path (generate → store → signed URL → retrieve → cost) can be verified with ≤2 paid calls.
2. **Success-path E2E (storage/signed-URL retrieval/cost-on-success) remains unverified live** — pending (1).
3. Production image output still needs object storage + the key + `studio_enabled` in the target environment (deployment config, per P0-7.3) — unchanged.

---

## 11. Git & safety confirmation — [EXECUTED]

- **No code, schema, migration, provider, or gateway-architecture change.** No job-table unification. This milestone added **only** this report.
- Branches unchanged: `main` `c3aa58e`, `release/p0-7-integration` `fe35799`, `feature/evidence-grounded-coach` `bb749bd`; `feature/creative-studio-cs3-image-mvp` @ `43f8a8a` (unchanged). **PR #2 and PR #3 untouched.** No merge/push of unrelated changes.
- Non-production throughout: localhost disposable PG :5601, local storage, `API_ENV=development`, demo auth; the demo throwaway test account was used in the browser.
- **No credentials exposed:** the `OPENAI_API_KEY` value was never read, printed, logged, or committed; no signed URL or key appears in this report.
- Within authorization: **1** real request (rejected), **0** successful paid generations (≤ 2); no load test, no retry loop, no billing/account changes.

**Stopping after reporting. Awaiting approval before CS-4.**

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
