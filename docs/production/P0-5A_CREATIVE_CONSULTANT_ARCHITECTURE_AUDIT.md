# P0-5A — Creative Generation & Consultant Architecture Audit

**Project:** DM Tool — Autonomous Growth Operating System · **Milestone:** P0-5A (READ-ONLY AUDIT)
**Date:** 2026-12-09 · **Repo:** Bhagath05/DM-Tool · **Branch:** `feature/evidence-grounded-coach`
**HEAD:** `bb749bd7d4864e6f05d431f7aa8d173ad5f0acc3` · **PR:** [#2](https://github.com/Bhagath05/DM-Tool/pull/2) (OPEN, unmerged)
**Mode:** No implementation. No source/model/migration/frontend/API change. No commit/stage/push/merge/deploy. No production access, no RLS/quota change. Only new file: this report.

> **Evidence labels:** **[VS]** verified in source (file+symbol read) · **[VT]** verified through tests · **[INF]** inferred from code/structure · **[NV]** not verified. No claim rests on a filename alone.

---

## 1. Executive summary

The building blocks for a unified, evidence-grounded creative consultant experience **already exist** — but they live in **three disconnected islands** that P0-5 must connect, not rebuild:

1. **Generation pipeline** (`generation/` + 5 executors → `generated_content` / `generated_ads` / `generated_visuals` / `campaign_plans` / strategy records). Reliable (P0-4F chapter), 202+poll wired end-to-end. **[VS]** But a job returns **one `result_content_id` + a tiny `result_summary` dict** — no recommendation, no confidence, no evidence, no variant group.
2. **Consultant/advisor** (`advisor/`) — a genuinely rich recommendation contract: `IntelligenceRecommendation` (observation/root_cause/recommended_action/expected_impact/confidence/`data_sources_used`), `CreativeEvaluationResponse` (verdict incl. **INSUFFICIENT_EVIDENCE**, `evidence_source` real-vs-fixture, alternatives/assumptions/risks/evidence, **`human_approval_required=True`**), persisted `AdvisorRecommendation` (confidence, `data_used`, `expected_result`, **`linked_asset_id`**, `generator_hint`), outcome tracking (`AdvisorOutcome`), effectiveness learning. Evidence is grounded (`belief/`, `trust/`, `coach/`, `strategist/` provenance), confidence is **evidence-capped** (`_confidence_cap`), and INSUFFICIENT_EVIDENCE is never fabricated. **[VS]**
3. **Creative Studio CS1** (`creative/` → `creative_project` / `creative_asset` / `creative_variant`) — real variant grouping, A/B (`ab_group_id`), `is_control`, `hypothesis`, per-variant `performance`, campaign/objective/business-profile links. **[VS]** But it is populated **only** by `creative/service.py` and `video/` — **never by the five generation executors.** **[VS]**

**The gap is the connective tissue, not the primitives:** generation results do not carry the consultant contract; variants are embedded list-fields (not stable, comparable, selectable rows); there is **no "recommended variant" / "user-selected variant" concept anywhere** **[VS]**; and the advisor contract is scoped to advisor/evaluation surfaces, not fresh generation output. The human-approval boundary (`agent_action_approvals`, publishing approve≠publish) is solid and reusable. **[VS]**

**Verdict: ACCEPTED WITH CONDITIONS.** The foundation can support P0-5 if the work **reuses** the advisor contract + CS1 grouping + the approval gate rather than spawning a parallel recommendation system. P0-5B must design ONE canonical contract that references existing entities. No implementation was performed.

---

## 2. Repository baseline & Git status — **[VS]**

| Check | Result |
|---|---|
| Branch / HEAD | `feature/evidence-grounded-coach` / `bb749bd` (unchanged) |
| `git status --short` | 29 tracked-modified + 30 untracked (incl. this report once written); **0 staged** |
| Tracked-diff fingerprint | `721c617d…` (byte-identical to the reliability baseline — no source touched) |
| Protected WIP files | all six present, untouched |
| Prior reports | 14 preserved (14 … 17E.6, 18) |

No application code, model, migration, frontend, or API contract was read-modified in this milestone.

---

## 3. Existing generation architecture (Audit A) — **[VS]** + **[VT]**

**Shared infrastructure:** `aicmo/modules/generation/` — `GenerationJob` ORM (`models.py`), `GenerationJobResponse` (`schemas.py`), `service.py` (`_EXECUTORS` registry, `register_executor`, `create_job`, `_claim`, `execute_job`, `safe_enqueue`, recovery), `tasks.py` (`run_generation_job` under `@tenant_job`), `router.py` (`GET /api/v1/jobs/{id}` + reconciliation ops router). Idempotency, atomic claim, queue recovery, provider-op ledger, metering SAVEPOINT, quota reservation, RLS-ready — all accepted in P0-4F.16→17E.6. **[VS][VT]**

**Per-executor** (each registers via `register_executor(<KIND>, execute)`; all write to the caller's session, never commit):

| Executor | Entry endpoint | Request schema | Asset table (result) | Returns |
|---|---|---|---|---|
| Content | `POST /api/v1/content/generate` | `content/schemas.py:GenerateRequest` | `generated_content` (`content/models.py`) | `content_id` + `{content_type, platform}` |
| Ads | `POST /api/v1/ads/generate` | `ads/schemas.py` | `generated_ads` (`ads/models.py`) | `ad_id` + `{image_render:{…}}` |
| Visuals | `POST /api/v1/visuals/generate` | `visuals/schemas.py` | `generated_visuals` (`visuals/models.py`) | `visual_id` + `{render:{…}}` |
| Campaigns | `POST /api/v1/campaigns/generate` | `campaigns/schemas.py` | `campaign_plans` (`campaigns/models.py`) | `campaign_id` + summary |
| Strategist | `POST /api/v1/strategist/generate` | `strategist/schemas.py` | strategy record | `record_id` + `{kind}` |

- Provider/model selection: one router (`llm/router.py`), default `openai/gpt-5.6`; images `gpt-image-1`. **[VS]**
- Persistence/metadata: each `generated_*` row carries its own fields; "variants" are **embedded list fields** (e.g. `content/schemas.py:cta_variants`, `ads/schemas.py:MetaAdVariant`/`hook_variants`) — **not separate rows**. **[VS]**
- Error/failure, tenant isolation, quota/metering: per P0-4F (server-authored identity, `execute_job` org/brand recheck, brand-scoped 404, SAVEPOINT metering, `reserve_and_create_job` for the 4 metered executors; Strategist unmetered). **[VS][VT]**
- Tests: `tests/generation/test_{content,ads,visuals,campaigns,strategist}_async_pg.py` (all green, P0-4F.18). **[VT]**

**Answers to the seven required questions:**

| # | Question | Answer | Evidence |
|---|---|---|---|
| 1 | One canonical representation for generated assets? | **No.** Four per-module tables (`generated_content/ads/visuals`, `campaign_plans`) + a separate CS1 `creative_asset`. | **[VS]** |
| 2 | Variants grouped under a common generation request? | **No** at the job level — a job has ONE `result_content_id`; variants are embedded list fields. CS1 `creative_project` groups variants but is not wired to generators. | **[VS]** |
| 3 | Asset ↔ brief/campaign/audience/objective association? | **Partial.** `GenerationJob.request_payload` holds the brief; CS1 `creative_project` has `campaign_id`/`objective`/`business_profile_id` but generators don't populate it. No objective FK from `generated_*`. | **[VS]** |
| 4 | Asset retrievable after refresh? | **Yes.** Job + `generated_*` rows are durable in Postgres; `GET /jobs/{id}` then `GET /{resource}/{id}`. | **[VS]** |
| 5 | FE distinguishes pending/completed/failed/partial? | **Yes.** `GenerationJobResponse.status` (queued/running/completed/failed) + `result_summary.image_render.state` (partial for ads/visuals); FE `status-pill`. | **[VS]** |
| 6 | Which model generated each asset? | **Partial.** The provider-op ledger records provider/model per op (`provider_operations`); `generated_*` rows don't all store it; not surfaced on the result. | **[VS]** |
| 7 | Reliable link job ↔ asset ↔ usage ↔ provider op? | **Yes.** `GenerationJob.result_content_id`; `usage_event.generation_job_id` (0087); `provider_operations.generation_job_id` (0086). | **[VS][VT]** |

---

## 4. Existing consultant/advisor architecture (Audit B) — **[VS]**

`aicmo/modules/advisor/` is a mature consultant layer:
- **Schemas (`advisor/schemas.py`):** `IntelligenceRecommendation` ("Full 6-field contract": `observation`, `root_cause`, `recommended_action`, `expected_impact`, `confidence 0-100`, `data_sources_used: list[DataSourceRef] (min 1)`, `impact_category`, `generator_hint`); `IntelligenceOpportunity` (adds `kind: content|ad`, `headline`); `CreativeEvaluationResponse` (full contract — see Audit C); `AdvisorRecommendationResponse` (persisted view); `AgentReport*`; `HealthScore`/`MarketingHealthResponse`; `AdvisorEmptyPlan` (explicit "insufficient data — no fake recommendations").
- **Persistence (`advisor/models.py`):** `AdvisorRecommendation` (`confidence`, `impact_score`, `impact_category`, `observation`, `root_cause`, `why`, `data_used` JSONB, `expected_result`, **`linked_asset_type`+`linked_asset_id`**, `generator_hint`, `outcome_summary`, status machine); `AdvisorOutcome` (baseline/outcome snapshots, `effectiveness_score`, `evaluate_after` — grounded after-the-fact measurement); `AdvisorEffectivenessScore` (learned effectiveness); `AdvisorMemoryEvent` (per-recommendation event log).
- **Execution bridge:** `advisor/router.py:POST /execute` → `ExecuteRecommendationResponse` (`asset_type`, `asset_id`, `content_asset_id`, `status: created|linked`, `preview_url`) — a recommendation→asset link already exists.
- Context/evidence: `brain.py`, `intelligence.py`, `intelligence_adapter.py`, `signals.py`, `effectiveness.py`, `outcomes.py`, `creative_evaluation_service.py`.

**Required-concept coverage:**

| Concept | Status | Evidence |
|---|---|---|
| Recommendation | **Implemented & persisted** | `AdvisorRecommendation.title/description`; `IntelligenceRecommendation.recommended_action` **[VS]** |
| Reason | **Implemented & persisted** | `AdvisorRecommendation.why`/`observation`/`root_cause`; `IntelligenceRecommendation.root_cause` **[VS]** |
| Confidence | **Implemented & persisted** | `AdvisorRecommendation.confidence`; evidence-capped (`_confidence_cap`) **[VS]** |
| Evidence | **Implemented & persisted** | `AdvisorRecommendation.data_used` (JSONB `DataSourceRef[]`); `data_sources_used (min 1)` **[VS]** |
| Expected result | **Implemented & persisted** | `AdvisorRecommendation.expected_result`; `expected_impact` **[VS]** |
| Business impact | **Implemented & persisted** | `impact_category` (revenue/lead/customer/time/cost) + `impact_score` **[VS]** |
| Recommended variant | **Not implemented** | no field anywhere **[VS]** |
| Alternatives | **Partially implemented** | `CreativeEvaluationResponse.alternatives` only (evaluation, not generation) **[VS]** |
| Next action | **Partially implemented** | `generator_hint` deep-link + task status; no explicit "next action" on a generation result **[VS]** |

**Conclusion:** eight of nine concepts exist in the advisor contract; they are **not attached to fresh generation results**, and **recommended-variant is entirely absent**.

---

## 5. Evidence & confidence integrity (Audit C) — **[VS]** (critical)

- **Evidence origin/references:** grounding is a cross-cutting pattern — `belief/grounding.py`, `trust/provenance.py`, `coach/grounding.py`, `strategist/grounding.py`, `marketing_brain/provenance.py`. `BeliefEvidence` references the source row **by id** + a short **provenance label** (never copies payloads/secrets); `DataSourceRef{key,label,value}` tags each evidence item. **[VS]**
- **Timestamps / traceability:** beliefs + evidence carry `TimestampMixin`; `AdvisorOutcome` snapshots baseline vs outcome with `evaluate_after`/`evaluated_at` — outcomes are traced to real data over time. **[VS]**
- **Facts vs assumptions:** `CreativeEvaluationResponse` separates `evidence`, `assumptions`, `risks`, `evidence_limitations`; `evidence_source ∈ {provider_verified, local_only, none}` explicitly flags real-vs-fixture data. **[VS]**
- **Confidence semantics/calibration:** `confidence: int (ge=0, le=100)` everywhere; **evidence-capped** via `advisor/intelligence.py:_confidence_cap` + `confidence_cap` (default 55) — not raw model output; `Belief.confidence_reason` records why. **[VS]** Formal statistical calibration against outcomes is **not** present (confidence is bounded + reasoned, not back-tested); **[INF]** a calibration loop would build on `AdvisorOutcome`/`AdvisorEffectivenessScore`.
- **Expected results grounded in history:** `AdvisorOutcome` + `AdvisorEffectivenessScore` provide the substrate; expected-result strings are model-generated but the system measures actual outcomes afterward. **[VS]**
- **Correlation vs causation:** `CreativeMetricDelta.significant` + sample sizes guard against over-claiming; no causal-inference engine. **[VS]**
- **Insufficient-evidence handling:** **`INSUFFICIENT_EVIDENCE` is a first-class verdict** (`CreativeEvaluationVerdict`), **never persisted/fabricated** (`creative_evaluation_service.py:321,337,352,420`), and `AdvisorEmptyPlan` returns an honest "not ready" instead of fake recommendations. **[VS]**

**The system can safely return `INSUFFICIENT_EVIDENCE`** and does not dress fabricated intelligence as insight. **These guarantees are NOT yet applied to creative generation results** — a generated asset today carries no evidence/confidence/grounding.

---

## 6. Creative variant architecture (Audit D) — **[VS]**

| Question | Finding |
|---|---|
| Variants belong to a common generation group? | **Two models.** Generators: embedded list fields in one `generated_*` row (no group). CS1: `creative_project` groups `creative_asset`/`creative_variant` + `ab_group_id` — but not wired to generators. |
| Stable variant identifiers? | **Only in CS1** (`creative_variant.id`). Generator list-field variants have no stable id. |
| Prompts/configs traceable? | `GenerationJob.request_payload` (whole brief); `provider_operations` (provider/model/key). Not per-variant. |
| Variants comparable? | **CS1 only** (`creative_variant.performance`, `is_control`, `variable_changed`, `hypothesis`). Generator variants not comparable as rows. |
| Concept of a recommended variant? | **No.** absent everywhere. **[VS]** |
| Explain why one variant is preferred? | **No** structured field. |
| Variant selection stored? | **No.** no selected-variant field. |
| User's selected variant tracked? | **No.** |
| Performance associable with selected variant? | **Structurally in CS1** (`creative_variant.performance` JSONB) but no selection to attach it to; generators have no per-variant performance hook. |

**Missing relationships (do NOT create in P0-5A):** a generation→variant-group link for the generator path; a stable per-variant identity across generators; a `recommended_variant` marker; a persisted `selected_variant` (human choice); a variant→performance association tied to the selection.

---

## 7. Frontend creative results journey (Audit E) — **[VS]**

Surfaces (`apps/web/src/app/(app)/`): `content/`, `ads/`, `visuals/`, `campaigns/`, `campaign-lab/`, `studio/`, `create/`, `library/`, `results/`, `publishing/`, `opportunities/`, `ai-coach/`, `overview/`.

Existing consultant components (`src/components/`): **`ui/business-metric.tsx`** (the Constitution `<BusinessMetric>`, used on ai-coach/opportunities/today/leads/analytics), `ui/confidence-bar.tsx`, `ai-recommends.tsx` (used in content + ads studios), **`why-generated-card.tsx` (used on content/ads/visuals result-cards)**, `evidence-provenance.tsx` (ai-coach + analytics), `ui/asset-footer.tsx`, `ui/status-pill.tsx`, `recommendation-task-status.tsx`, `performance-engine-card.tsx`; libs `recommendation-engine.ts`, `stats/confidence.ts`. **[VS]**

**202+poll client:** fully wired in `src/lib/api.ts` (submit → poll `GET /jobs/{id}` → on completed fetch `/content|/ads|/visuals|/campaigns/{result_content_id}`). **[VS]**

**Current journey — Brief → Generation → Result → Review → Selection → Approval → Publishing:**
- **Brief → Generation:** working (studio forms; `ai-recommends` deep-links from opportunities via `generator_hint`). **[VS]**
- **Generation → Result:** working (poll + fetch; `result-card.tsx` renders the asset + a `why-generated-card`). **[VS]**
- **Where it breaks:** the `why-generated-card` on a result is fed by the *initiating* request/recommendation context, **not** a backend recommendation attached to the *result* — `GenerationJobResponse` and the `generated_*` endpoints carry **no** confidence/evidence/expected-result/recommended-variant. **[VS]/[INF]** So the result is not yet an evidence-grounded consultant recommendation.
- **Selection:** no "choose this variant" UX backed by persistence (no selected-variant model). **[VS]**
- **Approval → Publishing:** exists separately (`publishing/`, approve≠publish) but is not yet joined to a generation-result selection flow. **[VS]**

The UI primitives for a business-owner-legible experience exist; they are **not yet composed into one evidence-grounded result→select→approve→publish journey** driven by a backend contract.

---

## 8. Human approval & execution boundaries (Audit F) — **[VS]**

- Preview without approval: **Yes** — generated assets are fetched/rendered read-only; nothing publishes on generation. **[VS]**
- Selection vs approval vs publication: `agent_action_approvals` separates propose → **approve** (`POST /agent-actions/{id}/approve`) → **execute** (`POST /agent-actions/{id}/execute`); `publishing/router.py` separates **approve** (`/posts/{id}/approve`) from **publish** (`/publish/{id}`). **[VS]**
- Approval persisted & tenant-scoped: `AgentActionApproval` (`TenantMixin`, status machine, `decided_by_user_id`, `expires_at`, `action_fingerprint` exact-action binding, `idempotency_key`, structured `result`). **[VS]**
- Auditable: yes (approval row + `advisor_memory_events` + audit logging). **[VS]**
- Revocable: approval has reject/expire; **explicit "revoke after approve"** not confirmed on this path. **[INF/NV]**
- Publish without explicit approval: **No** — consequential actions gate on `agent_action_approvals`; the LLM `reason`/`expected_effect` are **display-only, never authoritative**. **[VS]**
- API and FE enforce the same boundary: backend is the trust boundary (tenant resolver + approval gate); FE mirrors it. **[VS]** (per CLAUDE.md trust-boundary table)

**Clean five-stage separation is available to reuse:** (1) AI recommendation → (2) user selection → (3) user approval → (4) execution → (5) performance measurement. A generated asset **never** implies permission to publish or spend. Stages (1) and (2) are the ones P0-5 must add for the generation path (selection + a result-scoped recommendation); (3)-(5) exist.

---

## 9. Reusable components & existing contracts (Audit G) — **[VS]**

**Reuse (do not duplicate):**
- Recommendation vocabulary: `IntelligenceRecommendation` / `CreativeEvaluationResponse` fields.
- Persistence: `AdvisorRecommendation` (+ `linked_asset_id`, `generator_hint`, `data_used`, `expected_result`) and its outcome/effectiveness tables.
- Evidence/grounding: `DataSourceRef`, `belief/` + `*/grounding.py`, `evidence_source` tagging, `_confidence_cap`, INSUFFICIENT_EVIDENCE.
- Variant grouping: CS1 `creative_project` / `creative_asset` / `creative_variant` (`ab_group_id`, `is_control`, `performance`, `source_kind`/`source_id`).
- Approval: `AgentActionApproval` + publishing approve/publish.
- Correlation: `GenerationJob.result_content_id`, `usage_event.generation_job_id`, `provider_operations.generation_job_id`.
- Frontend: `<BusinessMetric>`, `confidence-bar`, `ai-recommends`, `why-generated-card`, `evidence-provenance`, `asset-footer`, `status-pill`; `recommendation-engine.ts`.

**Avoid:** a second recommendation table parallel to `advisor_recommendations`; a new evidence system parallel to `belief`/grounding; a new approval mechanism parallel to `agent_action_approvals`; a third asset model.

---

## 10. Architecture gaps (consolidated)

| Gap | What exists | What's missing | Recommended action |
|---|---|---|---|
| **G1 — Result lacks a recommendation contract** | `GenerationJobResponse` (`result_content_id` + tiny `result_summary`) | confidence/evidence/expected-result/business-impact/recommended-variant/alternatives/next-action on the *result* | P0-5B: a result-scoped `CreativeRecommendation` contract reusing advisor fields |
| **G2 — No recommended/selected variant** | CS1 variant rows; generator list-field variants | `recommended_variant`, persisted `selected_variant` (human choice), "why preferred" | P0-5B schema + P0-5C persistence (reuse `creative_variant` or a light grouping) |
| **G3 — Generators not linked to CS1 grouping** | CS1 `creative_project/asset/variant`; `source_kind`/`source_id` hook | generators never create project/variant rows | P0-5C: bridge generator output into a grouping (reuse CS1 `source_kind`/`source_id`) |
| **G4 — Advisor contract not attached to generation** | advisor contract + `linked_asset_id` + `generator_hint` + `/execute` | the inverse link (generation result → recommendation), evidence on the result | P0-5C: produce + persist a recommendation for a generation result, reusing `AdvisorRecommendation` |
| **G5 — No backend enforcement of the contract on results** | advisor schemas validate their own surfaces | result endpoints don't require the 4-field contract; no fail-closed/INSUFFICIENT_EVIDENCE on results | P0-5C: schema validation + safe downgrade at the service/API layer |
| **G6 — Journey not composed** | all FE primitives exist | one result→select→approve→publish flow bound to the contract | P0-5D/E: compose existing components; no new design language |

---

## 11. Proposed canonical recommendation contract (Audit §10A)

A single **`CreativeRecommendation`** object (name indicative), **reusing** existing field vocabulary, attached to a generation result — not a new parallel system. Separate **factual evidence** from **model interpretation**:

```
CreativeRecommendation:
  # --- identity / linkage (reuse existing entities) ---
  generation_job_id: UUID            # -> GenerationJob
  result_ref: {kind, asset_id}       # -> generated_content|ads|visuals|campaign_plans (or creative_asset)
  business_objective_ref: UUID|null  # -> growth_objective / campaign_plans
  campaign_ref: UUID|null
  # --- model interpretation (LLM-authored, DISPLAY) ---
  recommendation: str                # recommended_action
  reason: str                        # root_cause / why  (<=140 chars per Constitution)
  expected_result: str               # expected_impact (ranged when uncertain)
  business_impact: {category: revenue|lead|customer|time|cost, line: str}
  recommended_variant: {variant_id, label, why_preferred} | null
  alternatives: [{variant_id, label, tradeoff}]
  next_action: {label, kind: select|edit|approve|publish}
  # --- factual evidence (server-derived, GROUNDED) ---
  confidence: int (0..100)           # evidence-capped (_confidence_cap), never raw model
  confidence_reason: str
  evidence: [DataSourceRef]          # id-referenced; min 1 OR verdict=INSUFFICIENT_EVIDENCE
  evidence_source: provider_verified | local_only | none
  assumptions: [str]
  evidence_limitations: [str]
  verdict: OK | INSUFFICIENT_EVIDENCE
  # --- governance (never auto-executes) ---
  human_approval_required: bool = true
```

Rules: `verdict=INSUFFICIENT_EVIDENCE` ⇒ no CTA, no fabricated confidence (mirror `CreativeEvaluationResponse` + `AdvisorEmptyPlan`); `human_approval_required` always true; factual fields are server-derived and grounded, interpretive fields are display-only (as `agent_action_approvals` already treats LLM text). **Persist** by reusing `AdvisorRecommendation` (+ its `linked_asset_id`/`generator_hint`/`data_used`/`expected_result`) rather than a new table.

---

## 12. Proposed backend/frontend architecture (Audit §10B–E)

- **A. Contract** — as §11; one object, reusing advisor + CS1 + DataSourceRef.
- **B. Asset↔recommendation relationship** — recommendation references `generation_job_id` (→ job → `result_content_id`), optional `creative_project_id`/`creative_variant_id` for grouped variants, `growth_objective`/`campaign` refs, and `evidence[DataSourceRef]`. Reuse `AdvisorRecommendation.linked_asset_id` for the asset pointer and `creative_variant` for stable variants.
- **C. Backend enforcement** — validate the contract at the **service/API layer** (Pydantic), reject or **safely downgrade** to `INSUFFICIENT_EVIDENCE` when evidence/fields are missing; the frontend is never the only enforcement layer (CLAUDE.md: backend Pydantic refuses to ship a recommendation missing the four fields). Fail-closed is the default.
- **D. Frontend experience** — compose existing components into one journey: result card (`result-card.tsx` + `asset-footer` + `status-pill`) → `<BusinessMetric>`/`ai-recommends`/`confidence-bar`/`why-generated-card`/`evidence-provenance` → variant chooser (recommended highlighted) → approve → publish. Clarity over density; business-owner legible.
- **E. Human approval** — reuse `agent_action_approvals` (approve) + `publishing` (publish); keep the five-stage separation; selection (new) is non-consequential and separate from approval; execution unchanged; performance via `AdvisorOutcome`/`creative_variant.performance`.

Preserve tenant isolation and the trust boundary throughout (backend is the only authority).

---

## 13. Prioritized implementation plan — P0-5B onward

- **P0-5A** — Architecture audit (this report). ✅
- **P0-5B** — **Canonical recommendation contract & schema design.** Define `CreativeRecommendation` (Pydantic), map every field to an existing entity, decide variant persistence (reuse `creative_variant` vs light grouping) + the `recommended_variant`/`selected_variant` additions, design the (additive) persistence on `AdvisorRecommendation` or a minimal join. Design only — present for review; no migration yet.
- **P0-5C** — **Backend validation, persistence & fail-closed behavior.** Produce + persist a grounded recommendation for each generation result (reusing grounding + `_confidence_cap`); enforce the contract (reject/downgrade to INSUFFICIENT_EVIDENCE); persist selected-variant; additive migration if needed (reviewed). Tests: contract enforcement, INSUFFICIENT_EVIDENCE, tenant isolation.
- **P0-5D** — **Creative result experience.** Compose existing FE components into the result→recommendation→variant-chooser journey; render the contract; fail-closed in UI (refuse to render on missing fields).
- **P0-5E** — **Human approval & publishing decision workflow.** Join selection → `agent_action_approvals` approve → `publishing` publish; audit; revoke semantics confirmed.
- **P0-5F** — **End-to-end integration, regression & acceptance.** Full regression on disposable infra; acceptance against the Constitution + the 2,864-test baseline staying green.

---

## 14. Acceptance criteria (for P0-5 overall)

Every generated creative result carries a **backend-enforced** recommendation contract (recommendation/reason/confidence/evidence/expected_result/business_impact/recommended_variant/alternatives/next_action); the backend refuses or safely downgrades (INSUFFICIENT_EVIDENCE) invalid/unsupported recommendations; confidence is evidence-grounded (never fabricated); a recommended variant is identified and the user's selection is persisted; selection is distinct from approval, and publishing requires explicit human approval; tenant isolation preserved; the existing reliability baseline (2,864 tests, `alembic check` exit 0) stays green; no parallel recommendation/evidence/approval system is introduced.

---

## 15. Risks & dependencies

- **R-a** — Two asset worlds (generator tables vs CS1). Bridging risks duplication; mitigate by choosing ONE canonical surface in P0-5B (recommend: keep `generated_*` as the produced asset, reuse `creative_variant` only for grouped-variant cases). **[INF]**
- **R-b** — Confidence must remain evidence-capped; do not let LLM-authored confidence leak as fact. Reuse `_confidence_cap` + `evidence_source`. **[VS]**
- **R-c** — INSUFFICIENT_EVIDENCE must be the default when grounding is thin (avoid fake ROI). **[VS]**
- **R-d** — Persistence choice (extend `AdvisorRecommendation` vs new join) needs an additive-migration review (P0-5C). **[INF]**
- **R-e** — Variant stability: generator list-field variants need stable ids if they become selectable. **[VS]**
- **Dependencies:** accepted P0-4F generation infra; advisor contract + grounding; CS1 variant model; `agent_action_approvals` + publishing; FE consultant components. All present. **[VS]**

---

## 16. Explicit exclusions (this milestone)

No implementation of P0-5B+; no schema/model/migration/API/frontend change; no new files beyond this report; no RLS activation; no quota/billing change; no deployment/production access; no dependency changes; no commit/stage/push/merge.

---

## 17. Final safety & Git confirmation — **[VS]**

- Branch `feature/evidence-grounded-coach`; HEAD `bb749bd` (unchanged); **PR #2 OPEN/unmerged**; **0 staged**.
- Tracked-diff fingerprint `721c617d…` byte-identical to baseline — **no source/model/migration/frontend/API modified**; the only new file is this report.
- Six protected WIP files untouched; all prior reports preserved.
- No deployment, production access, RLS activation, quota/billing change, secret access, or destructive git.
