# P0-5D — Creative Result Experience (Frontend)

**Project:** DM Tool — Autonomous Growth Operating System · **Milestone:** P0-5D (frontend implementation + verification)
**Date:** 2026-12-15 · **Repo:** Bhagath05/DM-Tool · **Branch:** `feature/evidence-grounded-coach`
**HEAD:** `bb749bd7d4864e6f05d431f7aa8d173ad5f0acc3` · **PR:** [#2](https://github.com/Bhagath05/DM-Tool/pull/2) (OPEN, unmerged)
**Scope:** Read-only frontend experience consuming the P0-5C.3 API. No backend/API-contract change, no migration, **no write paths** (selection/approval/publish are P0-5E). No commit/stage/push/merge/deploy; no production access/config.

---

## 1. Reconnaissance findings

- **Generation result flow:** each studio (`content`/`ads`/`visuals`/`campaigns`) calls `api.<kind>.generateAndAwait(payload)` which **submits → polls `GET /api/v1/jobs/{id}` → fetches the asset** and returns the asset only — the terminal **job id was discarded** (`src/lib/api.ts`). The content studio (`src/app/(app)/content/_components/studio.tsx`) renders the asset via `<ResultCard item={GeneratedContent}>`.
- **Recommendation is keyed by `generation_job_id`** (P0-5C.3) — so the result surface needed the job id, which the studio didn't retain. There is no content→job reverse lookup.
- **API client:** typed (`GenerationJob`, etc.); no recommendation types or `getRecommendation` method existed.
- **Existing consultant components:** `ConfidenceBar`, `Card`, `BusinessMetric`, `ai-recommends`, `why-generated-card` (local "why" cards from `item.strategy`, a different system), `evidence-provenance` (uses a separate learning-provenance endpoint). None consumed the P0-5C.3 recommendation.
- **Design system / tests:** shadcn-style `Card` + Tailwind tokens (`ai`/`watch`/`muted`); tests = **vitest + @testing-library/react** (jsdom), with the `vi.mock("@/lib/api", …)` pattern.
- **Best integration point:** the content studio result area, via a **reusable, job-id-driven panel** (not a parallel experience). The job id is surfaced through a new optional, non-breaking `onJob` callback on `generateAndAwait`.

**Plan (executed):** add recommendation TS types + `api.jobs.getRecommendation` + a non-breaking `onJob` callback → build one reusable `CreativeRecommendationPanel` (4 states + network error, read-only) → wire it into the content studio → component tests + lint/typecheck/build.

---

## 2. UX & architecture decisions

- **One reusable component** `CreativeRecommendationPanel({ jobId, initial? })` owns all states; mounting it elsewhere is a one-liner — **no parallel recommendation architecture, no duplicated generation experience.**
- **Authoritative read:** the panel always fetches `GET /jobs/{id}/recommendation`; the embedded `GenerationJob.recommendation` snapshot is accepted only as an optional `initial` convenience (shown instantly, then replaced by the authoritative read).
- **Asset stays primary:** the panel renders **below** the existing `ResultCard`; the creative remains the visual focus. Existing copy/regenerate/save/delete/share behavior is untouched.
- **Honesty first:** null/deferred fields are omitted (no fabricated confidence/evidence/outcomes/numbers); a recommendation API error is a recoverable "couldn't load" state, never a generation failure.
- **Read-only:** no selection/approval/publish controls; no inert controls dressed as actionable (P0-5E owns writes).

---

## 3. Files changed

| File | Change |
|---|---|
| `apps/web/src/lib/api.ts` | **Types:** `DataSourceRef`, `CreativeResultRef`, `CreativeVariantView`, `CreativeRecommendationView`, `RecommendationReadState`, `CreativeRecommendationReadResponse`; optional `GenerationJob.recommendation`. **Client:** `api.jobs.getRecommendation(jobId)`. **Non-breaking:** `onJob` callback on `content.generateAndAwait`. |
| `apps/web/src/components/creative-recommendation-panel.tsx` | **NEW** — the read-only panel (4 states + network error). |
| `apps/web/src/components/creative-recommendation-panel.test.tsx` | **NEW** — 9 component tests. |
| `apps/web/src/app/(app)/content/_components/studio.tsx` | Capture `jobId` via `onJob`; clear it on recent-select; mount `<CreativeRecommendationPanel jobId={jobId} />` under the result. |
| `docs/production/P0-5D_CREATIVE_RESULT_EXPERIENCE.md` | **NEW** — this report. |

No backend file, no migration, no protected file changed.

---

## 4. API integration details

- **Authoritative:** `api.jobs.getRecommendation(jobId)` → `GET /api/v1/jobs/{jobId}/recommendation` → `CreativeRecommendationReadResponse { available, state, recommendation }`. Uses the existing authenticated `request()` client (cookie + CSRF + tenant headers) — no new client.
- **Job id surfaced** by `generateAndAwait(payload, { onJob })` (called with the terminal job before the asset fetch) — additive and backward compatible; the asset remains the return value and all existing callers are unaffected.
- **Embedded snapshot** (`GenerationJob.recommendation`) may seed the panel's initial view but is never treated as authoritative; the dedicated read always runs.
- **No N+1 / no duplicate polling:** the panel issues exactly one read per job id (via `useEffect` keyed on `jobId`); it never polls generation and never invokes a build/provider.

---

## 5. All four recommendation states + network error

| State | UI | Verified |
|---|---|---|
| `available` | "What we recommend" card: recommendation, plain-English reason, business-impact label, exact persisted expected-result text, confidence bar (only if supplied), evidence list (only if present), recommended vs selected variant, approval note. | `test_*_returns_contract`, `*_variants_distinct`, `*_omits_deferred` |
| `generation_pending` | "Your creative is still being prepared… the recommendation will appear once ready." No recommendation shown; respects existing polling. | `*_pending` |
| `generation_failed` | Panel renders **nothing** — the studio's existing failure experience stands; never presents a recommendation as if generation succeeded. | `*_renders nothing for a failed generation` |
| `not_generated` | "An AI recommendation isn't available for this creative. You can still use, edit, and publish it." Asset stays usable; does not imply generation failed; does not claim evidence was evaluated. | `*_completed with no recommendation` |
| **network/API error** | Recoverable "We couldn't load the AI recommendation right now. Your creative is ready and unaffected." + **Try again** (re-reads only). Never a generation failure; raw exception strings never surfaced. | `*_recoverable error … and retries` |
| no `jobId` | Renders nothing; never calls the API. | `*_renders nothing without a jobId` |

**Fabrication guards (verified):** confidence shown only when numeric; evidence/impact/variant sections omitted when absent; expected-result is the exact persisted text; no ROAS/CAC/conversion/revenue computed anywhere; deferred fields (`confidence_reason`, `evidence_source`, `assumptions`, `limitations`, `next_action`, `impact_metric/horizon/basis`, `alternatives`, `approval_reference`) are null/empty and not rendered as content.

---

## 6. Accessibility & responsive behavior

- Plain-English labels ("What we recommend", "Why", "What to expect", "Evidence we used", "AI recommends", "You selected").
- Semantic headings (`CardTitle` with `id` + `aria-labelledby`), `aria-busy` on the loading card, `aria-hidden` on decorative icons, a real `<button>` for Try again (keyboard-focusable).
- Responsive: the error row stacks on mobile (`flex-col sm:flex-row`); the confidence bar is width-capped; the card is fluid. Loading uses a spinner consistent with existing cards.
- Clear hierarchy: the recommendation sentence leads; supporting fields are secondary; the creative asset above remains the primary focus.

---

## 7. Tests run with exact results

- **New `creative-recommendation-panel.test.tsx` — 9 passed / 0 failed:** no-jobId (no API call); available contract (authoritative fields, impact label, exact expected-result, evidence, recommended variant, "haven't selected yet", approval note); confidence-only-when-supplied + deferred fields omitted; recommended vs selected distinct; pending; failed (renders nothing); not_generated (asset still usable); recoverable error + retry; embedded-snapshot-then-authoritative.
- **Full web suite — `pnpm vitest run`: 75 files, 749 tests passed / 0 failed** (includes the new 9; zero regression to existing generation-polling and result-page tests).

*(Two tests failed on a first run — a raw error message surfaced instead of the friendly one, and a loading-flash clobbered the initial snapshot; both fixed in the component, then all 9 pass.)*

---

## 8. Build / lint / type-check results

- **Typecheck** (`pnpm typecheck` = `tsc --noEmit`): **pass** (0 errors).
- **Lint** (`eslint` on changed files): **pass** (0 errors).
- **Production build** (`pnpm build` = `next build`): **✓ Compiled successfully in 22.6s**; 38/38 static pages generated; no errors.
- **Backend:** not touched (no API-contract change — the TS types mirror the already-shipped P0-5C.3 contract); the 2,893-passing backend baseline is unaffected and was not re-run (no backend files changed this milestone).

*(A live browser walkthrough of the `available` state requires a completed job with a persisted recommendation — i.e., a seeded business brain + grounded signals through the worker — which is backend/data setup out of scope for a frontend milestone. Behavior is verified via the 9 component tests across every state + the production build.)*

---

## 9. Git status & protected-file verification

- Branch `feature/evidence-grounded-coach`; HEAD `bb749bd` (unchanged); **PR #2 OPEN/unmerged**; **0 staged**.
- Changed this milestone (all non-protected): `apps/web/src/lib/api.ts`, `apps/web/src/app/(app)/content/_components/studio.tsx`; new `creative-recommendation-panel.tsx` + its test + this report.
- **The six protected files are untouched** — their pre-existing WIP diffs are preserved exactly (`.claude/launch.json`, `apps/api/aicmo/config.py`, `apps/api/aicmo/modules/advisor/schemas.py`, `apps/api/tests/security/test_csv_safety.py`, `apps/api/tests/security/test_ssrf.py`, `apps/web/src/app/page.tsx`). I edited `content/_components/studio.tsx`, a different file from the protected `src/app/page.tsx`.
- No commit/stage/push/merge/deploy; no production access/config; no backend/migration change; no `git add .`/`-A`; no destructive git.

---

## 10. Known limitations & remaining work

- **Wired into the content studio only.** The panel is generic (job-id-driven); adopting it in `ads`/`visuals`/`campaigns` is a one-line mount + the same `onJob` capture in their `generateAndAwait` calls — **remaining work** (deferred to keep the change focused and low-risk).
- **Recent/selected items** show no recommendation (no job context; a content→job reverse lookup doesn't exist). The panel renders nothing there — honest, not an error.
- **Deferred contract fields** (confidence_reason, evidence_source, assumptions, limitations, next_action, impact_metric/horizon/basis, alternatives, approval_reference) are not yet persisted by the builder (P0-5C.2) so they render as honest absences; surfacing them depends on a future builder+schema stage.
- **No live preview** of the `available` state (requires backend-generated recommendation data); covered by component tests + build.

---

## 11. P0-5E write paths — NOT implemented (confirmed)

This milestone is strictly **read-only**. **No** variant-selection write, **no** recommendation approval, **no** publishing/campaign execution, **no** backend recommendation logic, **no** migration, **no** provider integration, **no** performance/outcome recording was implemented. The panel surfaces the AI-recommended vs user-selected variant distinctly and renders the approval requirement as information only — it exposes **no** actionable write control. Variant selection and approval are P0-5E.
