# CS-3.1.3 — Upgrade to GPT Image 2.6 Sunburst + Success-Path Verification

**Project:** DM Tool — Autonomous Growth Operating System
**Milestone:** CS-3.1.3 (approved model swap + real-provider success verification)
**Date:** 2026-12-17
**Branch:** `feature/creative-studio-cs3-image-mvp` @ `27d46c0` (+ uncommitted CS-3.1.3 changes)
**Approved model:** `gpt-image-2.6-sunburst` (replaces the retired `gpt-image-1`)
**Reference:** CS-3.1 / CS-3.1.2 reports; OpenAI Images API docs.

**Evidence tags:** **[EXECUTED]** run this session · **[DB]** verified in the local database · **[LOG]** server log · **[BROWSER]** live UI · **[DOCS]** official OpenAI reference.

---

## 1. Final verdict

# ✅ ACCEPTED

The retired `gpt-image-1` was replaced consistently with the approved `gpt-image-2.6-sunburst`, and the **real-provider success path is now fully verified end-to-end** with **2 successful paid generations (exactly the authorized maximum)**. Both produced genuine images that were stored, retrieved via signed URL, displayed, and recorded with accurate provenance and **real token usage**. Cost is handled honestly (the token-priced model has no published flat rate, so no cost is fabricated — the trusted `usage` tokens are captured instead). One real display defect was found and fixed (relative signed-URL → absolute). Full regression is green.

---

## 2. Paid calls & cost

- **Successful paid generations: 2 of 2 authorized** (stopped at the limit).
- **Real usage per generation: 1,492 tokens** (captured from the provider's inline `usage` object) [DB]/[LOG].
- **`cost_cents`: null** on both — gpt-image-2.x is token-priced and the official Images API reference publishes no per-token rate, so **no dollar cost is fabricated**; the real token usage is surfaced instead. `creative_cost_event = 0` (no false/duplicate cost) [DB].

---

## 3. Official API compatibility — [DOCS]

From the OpenAI Images API reference (`POST /v1/images/generations`):

| Aspect | Finding | Adapter compatibility |
|---|---|---|
| Endpoint | `POST /v1/images/generations` (same as before) | ✅ unchanged |
| `gpt-image-1` | **shut down 2026-10-23** | confirms the retirement |
| `gpt-image-2.6-sunburst` | listed as a valid model | ✅ now targeted |
| `quality` | `low/medium/high` supported for GPT-image models (`xhigh/max` are 2.5-only) | ✅ we send `medium`/`high` |
| `size` | enum includes `1024x1024`, `1024x1536`, `1536x1024` | ✅ our mappings valid |
| `response_format` | **unsupported** for GPT-image models; always base64 | ✅ we omit it, read `b64_json` |
| `usage` | returned inline (`input_tokens`, `output_tokens`, `total_tokens`) | ✅ we capture `total_tokens` |
| Pricing | **not in the API reference** (token-priced) | → cost unknown, not fabricated |
| Idempotency-Key | not documented on the page (platform-level) | kept (harmless; preserves retry idempotency) |

No gpt-image-1 request/response behavior was assumed; the live calls confirmed compatibility.

---

## 4. Implementation changes (focused) — [EXECUTED]

| File | Change |
|---|---|
| `providers/images/openai.py` | model `gpt-image-1` → **`gpt-image-2.6-sunburst`** (`_MODEL`); capture `usage.total_tokens`; `cost_cents=None` (no fabricated flat price); docstring/comments updated; quality(medium/high)+size+b64 unchanged (verified compatible) |
| `providers/images/base.py` | `ImageRenderResult.cost_cents: int → int \| None`; add `usage_tokens: int \| None` |
| `modules/visuals/render.py` | `cost_cents=result.cost_cents or 0` (NOT-NULL legacy column tolerates the new None) |
| `creative/design/image_providers.py` | `ImageGenResult.cost_cents → int\|None` + `usage_tokens`; thread usage; fallback label → sunburst |
| `creative/gateway/executor.py` | dispatch guard → `gpt-image-2.6-sunburst`; `GenerationOutput.usage_tokens`; pass through |
| `creative/gateway/service.py` | result dict carries `usage_tokens` (success + failure) |
| `creative/gateway/schemas.py` | `ModelResult.usage_tokens` |
| `creative/gateway/registry.py` | `model_id` → sunburst; `display_name` "OpenAI GPT Image 2.6 Sunburst"; `cost_cents=None`, `cost_unit=None` (token-priced; no fabricated estimate) |
| `lib/api.ts` | `GatewayModelResult.usage_tokens`; **new `mediaUrl()` helper** (resolve relative signed URL → API origin) |
| `studio/_components/gateway-image-studio.tsx` | show "Tokens used"; use `mediaUrl()` for `<img>` / links / thumbnails (defect fix) |
| tests | `test_gateway.py` + `test_gateway_cs3.py` (+3 new) + the frontend test updated to the new model/usage/cost reality |

No new provider, no new gateway, no job-table unification, no migration, no architecture change.

### Defect found + fixed
The gateway's signed `image_url` is a **relative** path (`/api/v1/media/creative?...`). In the split-origin dev setup (web :3001, API :8000) the browser resolved it against :3001 → **404** (broken preview). Fixed with the `mediaUrl()` helper that prepends the API origin for relative paths (absolute/S3 URLs pass through). **Verified: the image now displays** [BROWSER].

---

## 5. Cost & usage accounting — [DB]/[LOG]

- **Trusted usage captured:** both jobs record `usage_tokens=1492` straight from the provider response — never client input.
- **No fabricated cost:** `cost_cents=null`; the UI shows "Tokens used: 1,492", not a made-up dollar figure.
- **No duplicate/false cost:** `creative_cost_event=0`; one job row per submission; the failed CS-3.1 job carries no cost.
- **Pricing follow-up:** when OpenAI's gpt-image-2.6 per-token price is published, wire it in the adapter to convert the captured tokens → cents (documented in the adapter).

---

## 6. Real-provider success evidence — [EXECUTED]

**Two real generations through `/studio/image` (Automatic mode):**

| | Generation 1 | Generation 2 |
|---|---|---|
| Brief | flat illustration of a green coffee cup | line drawing of a potted succulent |
| Provider call | `POST …/v1/images/generations → 200 OK` [LOG] | `200 OK` [LOG] |
| Status | **succeeded** | **succeeded** |
| Model/provider | gpt-image-2.6-sunburst / openai | same |
| Size / time | 1024×1024 / 18.3s | 1024×1024 / 14.7s |
| Usage tokens | 1,492 | 1,492 |
| Bytes stored | 819,470 (PNG) | stored (distinct key) |
| Storage key | `gateway/<brand>/ca1746c1…/…png` | `gateway/<brand>/658b86e9…/…png` (**distinct**) |

- **Job lifecycle:** running → `succeeded` (no false success; the earlier CS-3.1 `gpt-image-1` call remains `failed`).
- **Storage + retrieval:** the signed URL returns the image at the API origin — **HTTP 200, `image/png`, 819,470 bytes** [BROWSER/JS]; the image **displays inline** and as a history thumbnail.
- **Fresh-session retrieval:** a fresh page load re-fetched history, re-signed the URL, and rendered the thumbnail [BROWSER].
- **History + provenance:** 3 jobs listed (2 succeeded + 1 failed) with accurate model/provider/size/time/tokens.
- **Repeatability + distinct assets:** 2 successful jobs with **distinct storage keys** and distinct images [DB].

---

## 7. Security & tenant isolation — [DB]/[EXECUTED]

- Both jobs carry server-derived `organization_id` + `brand_id`; `get_job`/`list_jobs` filter by both (unit-tested; 1 distinct brand/org) [DB].
- Automatic selected the single **verified** model; manual/compare gating unchanged; **retired `gpt-image-1` is not in the catalog and the executor refuses it** (new test).
- Signed URLs: short-lived, HMAC-signed (local) / presigned (S3); raw key never public; signing failure degrades to no-preview (unit-tested).
- Cost is server-recorded from trusted usage; client cannot set it.

---

## 8. Test results (Phase 5) — [EXECUTED]

| Suite | Result |
|---|---|
| Gateway + CS-3.1.3 (`test_gateway.py` + `test_gateway_cs3.py`, incl. 3 new: model-id, retired-model-rejected, adapter request/response/usage with mocked client) | **23 passed** |
| Full backend regression (disposable PG17) | **2,988 passed / 1 skipped / 0 failed** |
| `alembic check` / head | exit 0 / `0092` (no migration) |
| Frontend full suite | **791 passed** |
| TypeScript / ESLint | clean / **0 errors** |
| Production `next build` | pass (`/studio/image` compiled) |

The 3 new backend tests cover: correct model selection, **no gpt-image-1 in the active execution path**, request compatibility (model/size/quality, no `response_format`), base64 response parsing, and usage/cost accounting.

---

## 9. Remaining blockers

1. **Official gpt-image-2.6 per-token pricing** — not published in the Images API reference; cost shown as token usage, not dollars, until a rate is configured. (Non-blocking; honest.)
2. Editor hand-off / approval hand-off / quota pre-reservation remain **CS-7** (unification) items, unchanged by this milestone.
3. Production image output still needs object storage (S3/R2) + the key + `studio_enabled` in the target env (deployment config).

---

## 10. Git & safety — [EXECUTED]

- No migration, no new provider/gateway, no job-table unification, no architecture change.
- **2** successful paid generations (= the authorized max); non-production throughout (localhost PG :5601, local storage, demo auth); no account/billing/config change.
- **No credentials exposed** — key read from env only; no signed URL or key in this report.
- Branches unchanged: `main` `c3aa58e`, `release/p0-7-integration` `fe35799`, `feature/evidence-grounded-coach` `bb749bd`; **PR #2 & PR #3 untouched**.
- **Not committed/pushed** (per the milestone instruction). `.claude/launch.json` not staged.

**Stopping after the report. Awaiting approval before CS-4.**

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
