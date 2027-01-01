# P0-6B — Navigation & Information Architecture Remediation

**Status:** Complete — pending acceptance
**Date:** 2026-12-17
**Reference audit:** `docs/production/DM_TOOL_PRODUCT_WALKTHROUGH_AND_UX_AUDIT.md`
**Predecessor (accepted):** P0-6A, P0-6A.1
**Scope discipline:** 4 P2 findings only. No P3 polish, no new milestone. Backend untouched.

---

## 1. Executive summary

P0-6B remediates the four **P2 (navigation / information-architecture)** findings from the
product walkthrough. All four are implemented, unit-tested, and verified in the running
application. The work is **frontend-only** — zero backend files changed — and **reuses existing
pages, components and services** rather than adding duplicate or placeholder surfaces.

| # | P2 finding | Fix | Status |
|---|---|---|---|
| F2 | Deep-links / refresh bounce to Today | Stop the `/dashboard` landing hint from hijacking deep-links | ✅ VERIFIED |
| F3 | Business Brain shows raw field keys + mixed "Brand/Business Brain" wording | Humanized labels + consistent "Business Brain" terminology | ✅ VERIFIED |
| F4 | Creative Studio has two competing generation entry points | One clear primary flow; brief demoted to an optional collapsed start | ✅ VERIFIED |
| F5 | No discoverable Campaigns surface | Surface the existing "Campaign planner" page in the primary nav | ✅ VERIFIED |

**Acceptance recommendation: ACCEPT.** Full regression is green — frontend (786 tests, tsc clean,
eslint 0 errors, production build passes) and backend (2,981 passed / 1 skipped / 0 failed, alembic
check clean). Protected surfaces (Today, AI Coach evidence, Business Brain evidence integrity,
Analytics, Publishing approval, Notification delivery/preferences) were preserved, not redesigned.

---

## 2. Stage 1 — Deep-link & refresh reliability (F2)

### Baseline / root cause (INSPECTION)
`TenantProvider` (which wraps the entire `(app)` route group with `enforceSuggestedRoute`) ran, on
**every cold mount**, a redirect to the backend's `suggested_route` whenever the current path
differed from it. For a healthy workspace user the backend `_suggest_route` returns **`/dashboard`**.
Result: cold-loading or refreshing any deep route (`/ai`, `/studio`, `/today/command-center`, …)
redirected to `/dashboard` → which itself forwards to `/today`. Deep-links and hard refreshes
silently bounced users to the Today dashboard.

### Acceptance criteria
- Cold-load / refresh of a deep route stays on that route.
- Genuine routing hints still enforced: `/onboarding/*` (new user) and `/orgs/select`.
- Auth / authz / tenant resolution unchanged (the redirect is a UX hint, never a trust boundary).

### Change
`apps/web/src/components/tenant-provider.tsx` — excluded the default-landing hint from enforcement:

```ts
// before: redirect whenever suggested_route !== current path
// after:  the "/dashboard" default-landing hint no longer hijacks a deep-link
if (
  enforceSuggestedRoute &&
  resp.suggested_route &&
  resp.suggested_route !== pathnameRef.current &&
  resp.suggested_route !== "/dashboard"
) {
  router.push(resp.suggested_route);
}
```

Onboarding redirects (`/onboarding/org`) and org-selection (`/orgs/select`) are unaffected — only
the healthy-user `/dashboard` hint is suppressed, which is exactly the one that was clobbering
deep-links.

### Verification
- **Unit (VERIFIED):** `apps/web/src/components/tenant-provider-deeplink.test.tsx` — 2 new tests:
  `suggested_route="/dashboard"` while on `/ai` ⇒ **no** `router.push`; `suggested_route="/orgs/select"`
  ⇒ push **is** called. Existing `tenant-provider.test.tsx` (15 tests) still pass.
- **Browser (VERIFIED):** cold-loaded `/ai`, `/studio`, `/today/command-center` — each stays on its
  own route (no bounce to `/today`). Re-confirmed after the production build + dev-server restart.

---

## 3. Stage 2 — Business Brain terminology & field labels (F3)

### Baseline (INSPECTION)
The Business Brain surface mixed "Brand Brain" and "Business Brain" wording, and the
"What we know / What we don't know" lists rendered **raw backend field keys** —
`business_name`, `target_audience`, `brand_tone`, `products_services`, and `evidence:audience` /
`evidence:market` / `evidence:business` — directly to the user.

### Acceptance criteria
- Consistent terminology across the surface.
- Raw field keys replaced with understandable labels.
- Evidence framework preserved: KNOW / DON'T-KNOW / LIMITATIONS / INSUFFICIENT_EVIDENCE, and
  evidence transparency not weakened.

### Changes
- `apps/web/src/app/(app)/brand-brain/_components/business-brain-panel.tsx`
  - Added `BRAIN_KEY_LABEL` map + exported `brainKeyLabel(key)` helper. It maps known profile and
    evidence keys to plain labels and **humanizes any unmapped key** (`evidence:<cat>` → "`<Cat>`
    insights"; snake_case → "Sentence case") so no raw key or colon can ever leak.
  - Applied to both the "What we know" and "What we don't know" lists (previously rendered `{k}`).
  - Renamed the panel's `SectionHeading` from "Business Brain" to **"Research & evidence"** to
    remove redundancy with the page title, keeping its description intact
    ("Evidence-backed understanding … facts stay facts, hypotheses stay hypotheses").
- `apps/web/src/app/(app)/brand-brain/page.tsx` — eyebrow, completeness label and error string
  "Brand Brain" → "Business Brain".
- `apps/web/src/app/(app)/brand-brain/discover/page.tsx` — "Brand Brain" → "Business Brain".

### Verification
- **Unit (VERIFIED):** `business-brain-panel.labels.test.ts` — 4 tests pinning the profile-key map,
  the evidence-key map, an unmapped `evidence:*` key, and a generic snake_case key (asserts no
  `evidence:` / `_` leaks).
- **Browser (VERIFIED):** eyebrow reads "BUSINESS BRAIN"; lists read "Business name / Website /
  Industry / Target audience / Brand voice" and "Products & services / Verified business facts /
  Audience insights / Market insights / Marketing insights"; Limitations block and the
  `INSUFFICIENT_EVIDENCE` competitor status remain exactly as before.

---

## 4. Stage 3 — Creative Studio: single primary workflow (F4)

### Baseline (INSPECTION)
`apps/web/src/app/(app)/studio/page.tsx` rendered **two competing generation starts** at the top:
`CreativeBriefPanel` ("AI Creative Brief → Generate brief") **above** the outcome intake
("What outcome do you want? → Generate campaign"). The page's own description
("State an outcome. Get a strategy and a set of editable creatives.") and an in-code comment
("Campaign intake — the priority flow") both identify the **outcome flow** as the intended primary,
yet the brief panel visually pre-empted it.

### Acceptance criteria
- One clear primary creation workflow.
- Both existing capabilities and generation integrations preserved.
- No unnecessary redesign.

### Change
- Reordered so the **outcome intake is the single primary start**, first after the header.
- Demoted the creative brief into a collapsed `<details>`:
  *"Prefer to start from a written brief? (optional — generates a strategy brief you can review
  first)"*, rendered below the primary flow. `CreativeBriefPanel` and the `generate()` integration
  are unchanged — only their placement/affordance changed. This honors the Creative Studio
  Constitution (LAW 1 — outcome-driven; asset/brief is not the primary object).

### Verification
- **Browser (VERIFIED):** primary "What outcome do you want? → Generate campaign" is the prominent
  first action; the brief is collapsed by default and **expands to the full "AI Creative Brief"
  panel** (Objective → Generate brief) on click — capability fully preserved.
- **Build/type (VERIFIED):** `tsc` clean; `create-hub.test.tsx` passes; production build compiles
  `/studio`. (Pure presentational reorder — no dedicated unit test added; behavior is covered by
  type-check, the existing studio test, and the browser check.)

---

## 5. Stage 4 — Campaigns information architecture (F5)

### Baseline (INSPECTION)
A **real** `/campaigns` page already existed — **"Campaign planner"** (multi-day funnel sequencing),
backed by a full API (`GET/POST /campaigns`, `GET/PATCH/DELETE /campaigns/{id}`) and the
`api.campaigns` client. It was **deliberately excluded from the primary nav** by the Phase-6.1
"minimal IA" decision (listed in `sidebar.test.tsx` `BANNED_HREFS`, reachable only via the command
palette or a direct URL). A first-time user had no discoverable path to it.

### Acceptance criteria
- A dedicated, discoverable Campaigns surface.
- Reuse existing components/services; avoid duplicate workflows or placeholders.

### Changes
- `apps/web/src/components/sidebar.tsx` — added `{ href: "/campaigns", label: "Campaigns",
  icon: CalendarRange }` to the **Create** group, between Creative Studio and Publishing; updated
  the nav doc-comment accordingly.
- `apps/web/src/components/sidebar.test.tsx` — moved `/campaigns` out of `BANNED_HREFS` and into
  `PRIMARY_LABELS` ("Campaigns") + `PRIMARY_HREFS` ("/campaigns"). `/campaign-lab` stays banned (it
  is the Learning Lab, already surfaced as a Measure tab).

This reuses the existing page + API with **no duplicate workflow and no placeholder** — the
Campaign planner (distinct from Creative Studio's creative generation) is simply made reachable.

### Verification
- **Unit (VERIFIED):** `sidebar.test.tsx` (6 tests) passes with the updated IA pins — nav now
  renders exactly the approved labels/hrefs including Campaigns, and still bans the legacy/duplicate
  routes.
- **Browser (VERIFIED):** "Campaigns" appears in the Create group (active-highlighted on
  `/campaigns`); the page loads the real Campaign planner (campaign type, duration, platform
  subset, outcome goal, tone override, Recent panel) — no placeholder.

---

## 6. Full regression (after all four stages)

### Frontend — VERIFIED
| Check | Command | Result |
|---|---|---|
| Unit/component tests | `pnpm exec vitest run` | **79 files, 786 tests — all passed** |
| Type-check | `pnpm exec tsc --noEmit` | **exit 0 (clean)** |
| Lint | `pnpm exec eslint src` | **exit 0 — 0 errors** (21 pre-existing warnings, none in P0-6B-touched files) |
| Production build | `next build` | **exit 0** — all routes compiled, incl. `/campaigns`, `/brand-brain`, `/studio`, `/today/command-center` |

> The production build was run with the web dev server stopped (to avoid `.next` contention),
> then the dev server was restarted and re-verified serving on :3001.

### Backend — VERIFIED (disposable PG17 + Redis)
| Check | Result |
|---|---|
| `alembic upgrade head` | **ok — head `0092_notification_delivery`** |
| `alembic check` | **exit 0 (ORM ↔ DB in sync, no pending migration)** |
| Focused: `tests/notifications/` + `tests/tenancy/` | **95 passed** |
| Full backend suite | **2,981 passed, 1 skipped, 0 failed** (exit 0) |

P0-6B changed **no backend files** (see §7), so this run re-confirms the accepted P0-6A.1 baseline
rather than exercising new backend code — the full suite is green end-to-end.

---

## 7. Git status & change surface

- **HEAD:** `bb749bd` (unchanged) — **0 commits, 0 staged, nothing pushed/merged/deployed.**
- **P0-6B edited exactly these frontend files:**
  - `apps/web/src/components/tenant-provider.tsx` (Stage 1)
  - `apps/web/src/components/tenant-provider-deeplink.test.tsx` (new, Stage 1)
  - `apps/web/src/app/(app)/brand-brain/_components/business-brain-panel.tsx` (Stage 2)
  - `apps/web/src/app/(app)/brand-brain/_components/business-brain-panel.labels.test.ts` (new, Stage 2)
  - `apps/web/src/app/(app)/brand-brain/page.tsx` (Stage 2)
  - `apps/web/src/app/(app)/brand-brain/discover/page.tsx` (Stage 2)
  - `apps/web/src/app/(app)/studio/page.tsx` (Stage 3)
  - `apps/web/src/components/sidebar.tsx` (Stage 4)
  - `apps/web/src/components/sidebar.test.tsx` (Stage 4)
- **Backend (`apps/api/**`) — untouched by P0-6B.** The many `apps/api` entries in `git status` are
  **pre-existing WIP from prior milestones** (P0-4F.*, P0-5*, P0-6A, P0-6A.1), preserved untouched.
- `.claude/launch.json` remains modified per its earlier explicitly-authorized demo-mode exception.

---

## 8. Protected-surface preservation

Per the P0-6B mandate, these were preserved and **not redesigned**:

- **Today dashboard** — untouched (Stage 1 fixes make it easier to *leave*, not altered).
- **AI Coach evidence honesty** — untouched.
- **Business Brain evidence integrity** — KNOW / DON'T-KNOW / LIMITATIONS / INSUFFICIENT_EVIDENCE
  framework intact; only wording/labels humanized (Stage 2).
- **Analytics**, **Publishing approval**, **Notification delivery/preferences (P0-6A/6A.1)** —
  untouched.

---

## 9. Verification legend

- **VERIFIED** — executed in this session (test run, build, or live browser check).
- **INSPECTION** — established by reading source/route tree, not a runtime assertion.
- **DEFERRED** — intentionally out of scope (P3 polish, other milestones).

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
