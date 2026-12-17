# CS-3 — Creative Studio Image MVP & Gateway Frontend — Implementation Report

**Project:** DM Tool — Autonomous Growth Operating System
**Milestone:** CS-3 (implementation; no merge/deploy/prod-DB change)
**Date:** 2026-12-17
**Branch:** `feature/creative-studio-cs3-image-mvp` (from release HEAD `fe35799`)
**Implementation commit:** `7a6b978` · **Docs commit:** see §10
**Reference:** `docs/production/CS-2_CREATIVE_STUDIO_COMPLETION_AUDIT.md`

**Evidence tags:** **[EXECUTED]** run this session · **[INSPECTION]** source-verified · **[BROWSER]** verified live in the running app · **[BLOCKED]** needs external authorization/credentials.

---

## 1. Summary & acceptance status

CS-3 delivers a **complete, usable, business-first image-generation workspace** driven by the **existing CS-1 gateway** — reuse-first, no new gateway, no new provider, no job-table unification. The core image vertical (brief → explainable model selection → generate → stored, signed preview → real provenance → history) is implemented, tested, and verified live. Two handoffs (open-in-editor, approval/campaign) and quota pre-reservation cross the parallel-systems boundary CS-2 flagged for **CS-7** and are **documented honestly, not faked**. Real paid-provider end-to-end is **BLOCKED** (no authorized key).

| Acceptance criterion | Status | Evidence |
|---|---|---|
| Submit an image brief through the new frontend | ✅ MET | [BROWSER] `/studio/image` renders + submits; [EXECUTED] component test |
| Gateway selects the verified model | ✅ MET | [BROWSER] "Auto … currently OpenAI Images"; [EXECUTED] selection tests |
| Generation job persisted & tracked | ✅ MET | [INSPECTION] `run_generation` persists `creative_generation_job`; [EXECUTED] gateway tests + new history list |
| Generated image stored & retrieved | ✅ MET (code) / [BLOCKED] (real paid gen) | storage `put`+`signed_url`; `image_url` signing tested; a real OpenAI call was not made |
| Opens in existing editor | ⏸ DEFERRED → CS-7 | requires gateway→`creative_asset`→`creative_design` bridge (see §6); surfaced honestly in-UI, not faked |
| Versions & provenance preserved | ✅ MET | design/revision layer untouched; gateway provenance (model/provider/time/cost) shown |
| Approval & campaign handoff | ⏸ DEFERRED → CS-7 | recommendation builder consumes `generation_jobs` (0084), not the gateway job (0083) (see §6) |
| Security & tenant-isolation tests pass | ✅ MET | [EXECUTED] 20 gateway tests + full regression; new tenant-scoped history test |
| No mock presented as a completed real integration | ✅ MET | deferred/blocked items labeled as such in UI + this report |

**Net:** the image MVP core is done and verified; the cross-system handoffs are honestly deferred to CS-7 (their prerequisite). I did **not** build fragile partial bridges.

---

## 2. Implemented changes

**Frontend (new image workspace, reuses the gateway):**
- `apps/web/src/app/(app)/studio/image/page.tsx` — route `/studio/image` (force-dynamic).
- `apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx` — the workspace component.
- `apps/web/src/app/(app)/studio/page.tsx` — a prominent "Generate a single image →" entry (additive; P0-6B outcome flow untouched).
- `apps/web/src/lib/api.ts` — `api.creativeGateway.{listModels, generate, getJob, history}` + types.

**Backend (additive, reuse-first):**
- `creative/gateway/schemas.py` — `ModelResult.image_url`, `JobResponse.created_at`, `JobList`.
- `creative/gateway/router.py` — read-time **signed `image_url`** per succeeded result (best-effort, never 500s) + `GET /creative/gateway/generations` history.
- `creative/gateway/service.py` — `list_jobs` (tenant-scoped, bounded to ≤100).

**Tests:**
- `apps/api/tests/creative/test_gateway_cs3.py` (4) + `gateway-image-studio.test.tsx` (5).

No existing gateway/registry/selection/executor/storage logic was modified — only extended.

---

## 3. Frontend workflow — [BROWSER] + [EXECUTED]

1. **Brief:** plain-language description (required) + business objective + audience + brand/style guidance + aspect ratio (populated from the available models' capabilities). These compose into the final prompt client-side.
2. **Model selection:** **Automatic** (default), **Choose a model** (manual), **Compare**.
   - Compare is **disabled unless ≥2 verified image models exist** (tooltip explains why). With one model it stays disabled.
   - Manual lists **only real verified models** ("OpenAI Images (openai)") — never fake alternatives — and shows "Only one image model is available right now." when there's a single model.
   - Automatic shows a plain-English explanation ("…currently OpenAI Images"); the server's own `explanation` is shown with the result.
3. **Generate:** single in-flight submission (button disabled while running → **no duplicate jobs**); terminal states succeeded/partial/failed; friendly messages for 409 (studio off), 403 (permission), 429 (quota), and generic failures. Estimated cost shown pre-run (registry), **actual cost shown post-run from the result** (never fabricated).
4. **Results:** image preview via the short-lived signed URL + provenance (model, provider, size, time, actual cost) + "Open full size". Compare renders results side-by-side.
5. **History:** recent generations for the brand (thumbnails + status).
6. **Unavailable state:** when no model is verified (e.g. no key), the UI shows the real `unavailable_reason` and disables generation — honest, not a fake success.

**Verified live** (signed in as the session's demo test account on localhost): the workspace renders, Automatic/Compare gating is correct, the single-model honesty message appears, cost estimate shows, and Generate is correctly disabled until a description is entered.

---

## 4. Backend & gateway integration — [INSPECTION]/[EXECUTED]

- Drives the **existing** gateway: `GET /creative/gateway/models`, `POST /creative/gateway/generations`, `GET /creative/gateway/generations/{id}`, and the new `GET /creative/gateway/generations` (history). All gated by `studio_enabled` (409) and `require_permission("content.read"/"content.create")`.
- The gateway runs **synchronously** (POST executes the image gen inline, stores bytes, records cost + AI audit, commits, returns the terminal job). The frontend treats the POST as the running→terminal transition; the GET endpoints allow re-fetch. (A future async refactor is a separate concern — not redesigned here.)
- New **signed `image_url`** is computed at read time from the stored `(backend, key)` via the existing `StorageBackend.signed_url`; failed results and signing errors yield `None` (no 500). The raw storage key is never returned as a public URL.

---

## 5. Storage implementation — [INSPECTION]

Object storage was **already implemented** (CS-2 under-stated it); CS-3 reuses it rather than rebuilding:
- `creative/storage/`: `StorageBackend` protocol (`put`/`signed_url`/`delete`), `LocalDiskBackend`, **`S3Backend`** (S3-compatible → works for AWS **and Cloudflare R2** via `S3_ENDPOINT_URL`), `validation.py` (MIME/size), `MediaPersistenceUnavailable`.
- **Private by default** (bytes live outside the web root; the signed URL is the only access path), **tenant-aware** (keys namespaced `gateway/{brand_id}/{job_id}/…`), **short-lived signed URLs** (default 1h), **fails loudly** in production when `MEDIA_BACKEND=local` (never silently loses assets), local dev storage supported.
- **No change to production bucket settings; no production data uploaded.** Selecting S3/R2 remains an environment config (`MEDIA_BACKEND` + creds) — unchanged by CS-3.

---

## 6. Quota, editor hand-off & approval — honest findings (no fragile partial)

Per CS-2 and re-verified this session, these cross a real system boundary and are **CS-7 (unification) prerequisites**, so CS-3 documents them rather than bolting on fragile partials:

- **Quota pre-reservation:** the gateway **records** cost (`creative_cost_event`) but the atomic reservation infrastructure (`billing/reservation.py`) is keyed on `UsageEvent`/`QuotaReservation` by `usage_kind` — a **different accounting system**. A safe reservation requires aligning gateway cost accounting with the UsageEvent/quota ledger (a broader change). **Not implemented as a partial.** Today: concurrency is bounded by the synchronous single-job execution; failed results are recorded as failed (no cost recorded when `cost_cents` is None); no duplicate usage rows are created by the gateway path.
- **Open in editor:** the editor loads a `creative_design`; `ImageLayer.asset_id` **must reference an owned `creative_asset`/`brand_asset`**, and `create_design` only references *owned* assets. The gateway stores a `storage_key` but creates no `creative_asset`. A clean hand-off needs a gateway-result → `creative_asset` → `creative_design` bridge (the asset also needs a `creative_project_id`). Surfaced in-UI as a next-milestone note; **not faked**.
- **Approval / campaign hand-off:** the recommendation builder (`advisor/creative_recommendation_builder.build_for_job`) consumes a **`generation_jobs` (0084)** row, not the gateway's **`creative_generation_job` (0083)**. Connecting them requires the CS-7 job-model unification (explicitly out of CS-3 scope). Documented; **not faked**.

---

## 7. Security & tenant-isolation findings — [EXECUTED]/[INSPECTION]

- **Tenant isolation:** `list_jobs` and `get_job` filter by `organization_id` **and** `brand_id`; new test asserts the history query is tenant-scoped and the limit is clamped (≤100). `run_generation` tenant-scoping + brand-required already pinned.
- **RBAC:** history/read require `content.read`; generate requires `content.create`; studio-off → 409. Unauthenticated → redirect to sign-in ([BROWSER] confirmed).
- **Invalid inputs:** invalid/unavailable `model_id` and unsupported aspect ratios are rejected by the selection engine (409) — pinned by existing gateway tests; the frontend only offers valid aspect ratios + verified models.
- **Signed URLs:** short-lived, HMAC-signed (local) or presigned (S3); the raw key is never a public URL; signing failures degrade to no-preview, never a 500 (tested).
- **Cost integrity:** cost is server-recorded from the provider result; the client cannot set it. The UI shows the estimate (registry) and the actual (result) separately.
- **Reference images:** the one verified model (`gpt-image-1`) does not support reference images; the UI does **not** offer a fake reference upload.

---

## 8. Test results — [EXECUTED]

| Suite | Result |
|---|---|
| Backend — gateway + CS-3 (`tests/creative/test_gateway.py` + `test_gateway_cs3.py`) | **20 passed** |
| Backend — full regression (disposable PG17) | **2,985 passed / 1 skipped / 0 failed** |
| Focused tenancy + notifications | **95 passed** |
| `alembic upgrade head` → `0092`; `alembic check` | **exit 0** (no schema change in CS-3) |
| Frontend — full suite | **791 passed** (incl. 5 new) |
| TypeScript `tsc --noEmit` | clean |
| ESLint (`src`) | **0 errors** (21 pre-existing warnings) |
| Production `next build` | **exit 0** — `/studio/image` compiled |

CS-3 added **no migration** (additive code only); the chain remains `…→0092`.

---

## 9. Real provider verification status — [BLOCKED]

- Integration tests use **deterministic mocks** (no paid calls) — image gen, storage, cost, and audit are all stubbed; the executor's real retry/timeout path is exercised by the existing suite.
- **No `OPENAI_API_KEY` is available in this session** (checked without printing it), and the task forbids unauthorized paid calls. The running demo backend reports OpenAI as *available*, so clicking **Generate** could trigger a real paid call — **I did not do so.**
- **Remaining verification: BLOCKED** — a real end-to-end image generation against an authorized (disposable) key is required to close the "generated image stored & retrieved" criterion at the provider level. Everything up to and including storage/signing is implemented and unit-tested.

---

## 10. Changed files & commit hashes

**Branch:** `feature/creative-studio-cs3-image-mvp` (base `fe35799`).
**Implementation commit `7a6b978`** — 9 files:
- `apps/api/aicmo/modules/creative/gateway/{schemas,router,service}.py`
- `apps/api/tests/creative/test_gateway_cs3.py`
- `apps/web/src/lib/api.ts`
- `apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx` (+ `.test.tsx`)
- `apps/web/src/app/(app)/studio/image/page.tsx`
- `apps/web/src/app/(app)/studio/page.tsx`

**Docs commit (this report):** appended after creation; see the branch log.

`.claude/launch.json` was **never staged** (local demo config preserved). No `.env`/credential files touched.

---

## 11. Remaining blockers

1. **Real-provider E2E — BLOCKED** (authorized OpenAI key needed; §9).
2. **Open-in-editor, approval/campaign hand-off, quota pre-reservation — CS-7** (unification prerequisite; §6).
3. **Production image output** still needs object storage (`MEDIA_BACKEND=s3|r2` + creds) + `studio_enabled` + the key (deployment config, per P0-7.3).

---

## 12. Branch safety confirmation — [EXECUTED]

- Created `feature/creative-studio-cs3-image-mvp` from the exact release HEAD `fe35799`; verified the starting commit before editing.
- **`main` (`c3aa58e`), `feature/evidence-grounded-coach` (`bb749bd`), and `release/p0-7-integration` (`fe35799`) are UNTOUCHED. PR #2 and PR #3 remain untouched.**
- No merge, deployment, or production database change. No migration run against production (disposable PG only). No secrets exposed.
- Dev servers + preview kept running; the demo session was re-authenticated with the session's own throwaway test account on localhost for verification.

**Stopping after CS-3 — awaiting approval before CS-4.**

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
