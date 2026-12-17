# DM Tool — Product Walkthrough & UX Audit

**Type:** Read-only product + UX evaluation (no fixes applied, no files/DB changed). · **Date:** 2026-12-16
**Evaluated build:** running dev app — web `localhost:3001` (demo mode), API `:8000`, Postgres `:5601`, Redis `:6399`.
**Perspective:** a first-time, non-technical business customer (demo workspace: *Acme Coffee Co. · Acme Espresso*, user *Demo Run*).
**Method:** drove the live app surface-by-surface with screenshots + network/DB inspection. Evidence is labelled **[UI]** (observed in the running app), **[NET]** (network evidence), **[REPRO]** (reproduced on a disposable DB), **[CODE]** (code inspection).

> No P0 findings. **One P1** (compound: notification-preference persistence — backend **and** frontend), 4× P2, 6× P3. The product's core consultant experience is genuinely strong and should not be redesigned.

---

## 1. Overall product assessment

DM Tool already *feels like an AI marketing consultant*, not an analytics dashboard — which is the stated product thesis, and it lands. Across every surface the app leads with **a priority, a reason, an expected result, and a next action**, and it is **honest about what it doesn't yet know** (hypotheses are labelled as hypotheses, confidence is framed as "the AI's confidence based on the reasoning shown," empty states say "no evidence yet" instead of inventing numbers). For a first-time owner the 10-second test passes on the home, coach, business-knowledge, and analytics surfaces.

The weaknesses are **not** in the AI or the core UX — they are **plumbing gaps between shipped backends and the UI**: notification preferences don't actually persist (the standout P1, now user-visible because P0-6A shipped real email delivery), inner-route deep-links/refreshes bounce to Today, and a few surfaces leak technical field names or offer two parallel entry points. These are fixable without redesigning anything that works.

**Verdict:** strong product core; prioritize the preference-persistence P1 and the deep-link P2, then polish.

---

## 2. Navigation & UX assessment

**Information architecture.** The left nav is grouped sensibly: **Today** (Today's Plan, Needs Approval), **Grow** (Leads, Opportunities, CRM, Market Intelligence), **Create** (Creative Studio, Publishing), **Marketing Brain**, **Measure**, **Settings** (Workspace). Discoverability is mostly good; Settings opens a complete hub (Organization, Team, Members, Roles, Audit log, Billing, Integrations, Notifications, Security, Usage & Limits). **[UI]**

**Consistency & polish.** One coherent design system (dark theme, cards, status pills, confidence bars), consistent "AI recommendation → why → expected result → confidence" pattern, and a consistent **human-in-the-loop** voice ("I can prepare actions — but I only act after you approve"). Empty states are honest and guide the next step everywhere. **[UI]**

**Problems.** (a) **Refreshing or deep-linking any inner route returns the user to Today** — a real navigation defect (§P2-F2). (b) A few **single-item nav groups** ("Marketing Brain", "Measure") and the "Settings → Workspace" label add minor friction. (c) **No dedicated "Campaigns" surface** — the campaign lifecycle is split across Creative Studio and Publishing.

---

## 3. Feature-by-feature findings

### 3.1 Today dashboard — **strong [UI]**
Priority-first: greeting → "Your priority is to launch your first lead page" → the #1 recommendation card (**AI recommendation · Leads impact · HIGH priority · 3 hours**) with **WHY THIS / EXPECTED RESULT (Likely 5-10 leads) / CONFIDENCE (70%)**, then stat tiles (Leads waiting / Posts ready / Opportunities / Tasks done — all honest zeros with plain-language sublabels) and a ranked **five-day plan** (Mon publish lead page · Tue lead magnet · Wed Instagram post), each with outcome + time + CTA. Passes the 3-question test. **Keep as-is.**

### 3.2 Navigation / IA — see §2.

### 3.3 AI Coach — **strong [UI]**
The "Why this recommendation?" expander is the highlight: for a new account it states plainly *"No validated results yet — this is a smart starting point to test, not something your own numbers have proven… any recommendation here is a hypothesis to validate, not an evidence-based claim."* Calibrated, non-fabricated, and exactly the right trust posture. **Keep as-is.**

### 3.4 Business Brain (`/brand-brain`) — **strong, with a plain-language gap [UI]**
*"Everything your AI marketer knows about you — facts stay facts, hypotheses stay hypotheses."* Shows **What we know / What we don't know**, explicit **Limitations** ("Market signals never include fabricated size/share/growth metrics… LLM interpretations remain hypotheses"), and INSUFFICIENT_EVIDENCE for competitors ("we never invent competitor companies"). This answers "does the business understand what the system knows?" — yes, transparently. **Gap (F3):** the know/don't-know lists display **raw field keys** (`business_name`, `target_audience`, `evidence:audience`, `evidence:market`) instead of human labels.

### 3.5 Creative Studio (`/studio`) — **good, with an entry-point ambiguity [UI]**
Outcome-driven and grounded ("State an outcome. Get a strategy and a set of editable creatives"; "Grounded in your business profile… never invented"). **Gap (F4):** two parallel generation starts on one screen — **"AI Creative Brief"** (Objective → *Generate brief*) and **"What outcome do you want?"** (outcome → *Get Leads*) — a first-timer can't tell which to use. Placeholder "I need 50 qualified cybersecurity leads" doesn't fit a coffee business (F8). (Generation not triggered — no provider configured + read-only.)

### 3.6 Campaign management / Publishing (`/publishing`) — **clear, but no "Campaigns" home [UI]**
Publishing is clean: *"Queue, approvals & platform health,"* stat row (Published / Scheduled / Queue length / Failed / Success rate / Avg publish), status filters (All / Scheduled / Published / Failed / Paused / Cancelled), honest empty state routing to Content/Creative Studio. **Gap (F5):** there is no dedicated "Campaigns" surface or nav entry; the lifecycle is split (generate in Studio → track in Publishing) with no "my campaigns" view.

### 3.7 Analytics (`/analytics`) — **strong [UI]**
*"How your business is growing… No vanity numbers — just the signals that grow the business."* Leads with plain language ("You have 0 leads across all channels and no landing pages published yet"), a **"DO THIS NEXT"** action, and **"What I looked at" / "Why this recommendation?"** evidence expanders; tabs for Performance / Social / Learning Lab / History; honest "Coming soon" where not yet live. Insight → action, not a metric wall. **Keep as-is.**

### 3.8 Notifications — **the P1 lives here (see §5) [UI][NET]**
In-app bell is a clean, honest empty-state center. The **Settings → Notifications** page is a **localStorage mock**: toggling a category issues **no backend request** (only Next.js chunks load), its categories (Weekly digest, New winner, Budget waste, Billing, Product announcements) **don't match the backend catalog**, and it shows no pause/resume or delivery-history UI. Its footer is honest ("Preferences save to this device") but now **stale** — the notifications backend shipped in P0-6A.

### 3.9 Overall UX — see §1/§2 + §4.

---

## 4. Critical usability problems (ranked)

- **P1 — Notification preferences are non-functional end-to-end** (§5). The single most important finding.
- **P2 — F2: refresh/deep-link bounces to Today.** Cold-loading `/ai`, `/studio`, `/today/command-center` each redirected to `/today` (3/3). Users lose their place on refresh; bookmarks and shared inner-page links break. In-app (client-side) nav works, which points at a cold-mount redirect (TenantProvider `enforceSuggestedRoute` → suggested_route). **[UI]**
- **P2 — F3: Business Brain leaks technical field keys** (`evidence:audience`, `business_name`) on a customer-facing surface — violates the plain-language rule. **[UI]**
- **P2 — F4: Creative Studio dual generation entry points** are ambiguous for a first-time user. **[UI]**
- **P2 — F5: no dedicated Campaigns surface / IA** — campaign lifecycle is discoverable only by inference. **[UI]**

---

## 5. Preference-persistence P1 findings (investigated, not fixed)

This is a **compound P1** with two independent breakages; today's live P0-6A email delivery turns a previously-invisible latent bug into a trust problem.

**(a) Backend — `PUT /api/v1/notifications/preferences` does not persist. [REPRO][CODE]**
The handler (`notifications/router.py::update_preferences`) calls `service.upsert_preferences`, which only `session.flush()`es; neither the handler nor `get_db` commits, and the codebase convention is explicit per-handler commit (19 routers commit; the generation endpoints commit). So the row is rolled back on session close.
- **Reproduced on a disposable DB** (app DB untouched): simulating the exact handler path → **`PERSISTED_ROWS_AFTER_PUT = 0`**; the identical upsert **with** an explicit `await session.commit()` → **`PERSISTED_ROWS_WITH_COMMIT = 1`**. The only missing piece is the commit.
- **Fix (one line):** add `await session.commit()` in `update_preferences` before returning the matrix.

**(b) Frontend — the Settings → Notifications page never calls the backend. [NET][CODE]**
`apps/web/src/app/(app)/settings/notifications/page.tsx` is an explicit Phase-10.1 **localStorage scaffold**. Toggling a category produced **zero** `/api/v1/notifications/*` requests (only Next.js RSC/chunk loads). Consequences: preferences live per-browser (lost on device switch / cache clear), the category list is hardcoded and **doesn't match the backend catalog**, the Email channel's "Active" state is hardcoded, and the new P0-6A endpoints (`GET /notifications/deliveries`, `/weekly-brief/pause|resume`) are unconsumed. The honest "saves to this device… backend in a future phase" copy is now **stale**.

**Net customer impact.** A first-time user who turns **off** "Weekly AI Coach digest" in Settings changes nothing the live dispatcher will honour — they will keep receiving the weekly brief email they tried to disable. The **only** currently-working way to stop it is the backend `POST /notifications/weekly-brief/pause` endpoint (which commits correctly), and it is not exposed in the UI.

---

## 6. Recommended improvements

1. **Fix (a):** one-line commit in `update_preferences` (restores server-side persistence).
2. **Wire the Settings → Notifications page to the real API:** replace the localStorage mock with `GET/PUT /notifications/preferences` (real catalog), add a **delivery-history** list (`GET /notifications/deliveries`) and a **pause/resume** control for the weekly brief (`/weekly-brief/pause|resume`), reflect the real email-channel status, and refresh the stale copy. This closes both halves of the P1 and surfaces the P0-6A work.
3. **Fix F2 (deep-link):** only enforce `suggested_route` when the current route is genuinely invalid for the user (e.g., no workspace), not on every cold mount — so refresh/bookmarks keep the user in place.
4. **F3:** map Business Brain know/don't-know keys to plain-language labels.
5. **F4:** collapse Creative Studio to a single, obvious "state an outcome → generate" entry; demote or merge the second panel.
6. **F5:** add a lightweight "Campaigns" view (or clearly route the campaign lifecycle) so it's discoverable.
7. **F6–F11:** unify "Brain" terminology, tailor placeholder examples, revisit single-item nav groups / the "Workspace" label, and confirm route latency in a production build.

---

## 7. Prioritized remediation roadmap

| Pri | Item | Effort | Why |
|---|---|---|---|
| **P1** | (a) One-line commit in `update_preferences` | XS | Restores preference persistence (proven). |
| **P1** | (b) Wire Settings → Notifications to the real API (prefs + history + pause/resume) | M | The user-facing half of the P1; surfaces shipped P0-6A. |
| **P2** | F2 — stop cold-mount redirect to Today | S | Fixes refresh/deep-link/bookmarks across the whole app. |
| **P2** | F3 — plain-language labels in Business Brain | S | Removes jargon on a key trust surface. |
| **P2** | F4 — single Creative Studio entry point | S | Removes first-run ambiguity. |
| **P2** | F5 — discoverable Campaigns surface | M | Closes the campaign-management IA gap. |
| **P3** | F6–F11 — terminology, placeholders, nav labels, latency check, topbar wrap | S each | Polish; schedule after the above. |

---

## 8. Already good — do NOT redesign

- **Today dashboard** — priority-first, ranked five-day plan, honest zeros. A model surface.
- **AI Coach evidence honesty** — hypotheses labelled, confidence calibrated, nothing fabricated.
- **Business Brain transparency** — know / don't-know / limitations / INSUFFICIENT_EVIDENCE (only the *labels* need humanizing).
- **Analytics** — "no vanity numbers," plain-language + "Do this next" + evidence expanders.
- **Publishing** — clear queue/approvals/health with status filters and an honest empty state.
- **Design system, human-in-the-loop voice, and honest empty states** throughout.

---

## 9. Scope / safety note

Read-only evaluation: **no fixes applied, no files modified, no database records changed, no new milestone started.** The backend P1 was reproduced on a **disposable** database; the running app's Postgres (`:5601`) was not touched. The toggle test wrote only to browser `localStorage`. **Both dev servers and the preview session remain running.** No P0 findings. Awaiting your prioritization before any implementation.
