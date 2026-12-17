# P0-5B — Canonical Creative Recommendation Contract & Schema Design

**Project:** DM Tool — Autonomous Growth Operating System · **Milestone:** P0-5B (DESIGN-ONLY)
**Date:** 2026-12-09 · **Repo:** Bhagath05/DM-Tool · **Branch:** `feature/evidence-grounded-coach`
**HEAD:** `bb749bd7d4864e6f05d431f7aa8d173ad5f0acc3` · **PR:** [#2](https://github.com/Bhagath05/DM-Tool/pull/2) (OPEN, unmerged)
**Mode:** Architecture design + schema specification only. No application/model/migration/frontend/API/env change; no commit/stage/push/merge/deploy; no production/RLS/quota change. Only new file: this report.

> **Evidence labels:** **[VS]** verified in source · **[INF]** inferred · **[NV]** not verified.
> **Decision labels:** **[REC]** recommended · **[APPROVAL]** requires user approval (touches schema/migration) · **[DEFER]** deferred · **[UNSUPP]** not supported by existing architecture.

---

## 1. Executive summary

Every required primitive exists; P0-5 is **connective design**, not a new engine. This report locks three decisions:

- **Asset identity → Option B [REC]:** a **typed asset-reference** `result_ref = {kind, id}` anchored on `GenerationJob`, reusing the in-repo `GenerationJob.kind`/`result_content_id` and `creative_asset.source_kind`/`source_id` conventions. **No canonical-table merge, no data migration, fully backward compatible.** `creative_asset`/`creative_variant` remain canonical only for the CS1/video grouped-variant world.
- **Persistence → Option B [REC] [APPROVAL]:** a thin **1:1 extension record `creative_recommendation`** (unique FK → `advisor_recommendations`, CASCADE), following the existing `AdvisorOutcome` 1:1-extension precedent. The shared contract (recommendation/reason/confidence/evidence/expected_result/impact/asset-link) stays in the **unchanged** `AdvisorRecommendation`; the extension holds only creative-specific structured fields. No duplicate recommendation system; `AdvisorRecommendation` is not modified (backward compatible). The new table needs an additive migration in P0-5C → **[APPROVAL]**.
- **Variants → [REC]:** stable variant identity = `{result_ref, variant_key}` for generator list-field variants (or `creative_variant.id` for CS1 grouped variants). **Recommended variant (AI)** and **selected variant (user)** are strictly separate fields; selection is a user action, never inferred from the recommendation.

Evidence rules reuse `DataSourceRef` + `_confidence_cap` + `evidence_source` + the first-class **`INSUFFICIENT_EVIDENCE`** verdict; confidence is always evidence-capped and never an LLM self-assessment. The API exposes the recommendation via a **dedicated endpoint (source of truth)** plus an **optional embedded snapshot** on the generation result — old clients ignore the new field. Human approval reuses `agent_action_approvals` + publishing (no second approval system). PQC-01 is recorded as a **separate** future security workstream (§15).

**Verdict: ACCEPTED WITH CONDITIONS** — the conditions are the two **[APPROVAL]** items (the `creative_recommendation` extension table + the stable-variant-key convention), to be built additively in P0-5C.

---

## 2. Repository baseline — **[VS]**

Branch `feature/evidence-grounded-coach`; HEAD `bb749bd` (unchanged); **0 staged**; tracked-diff fingerprint `721c617d…` (byte-identical to the reliability baseline — no source touched). Six protected WIP files untouched; 15 prior reports preserved. This milestone changes no code.

---

## 3. P0-5A findings revalidation — **[VS]**

Re-verified in source this milestone:
- Generation: `GenerationJob` (`result_content_id` 1:1, no variant group) + 5 executors → `generated_content`/`generated_ads`/`generated_visuals`/`campaign_plans`/strategy; 202+poll in `src/lib/api.ts`.
- Advisor: `IntelligenceRecommendation`, `CreativeEvaluationResponse` (incl. `INSUFFICIENT_EVIDENCE`, `evidence_source`, `human_approval_required=True`), persisted `AdvisorRecommendation` (confidence/`data_used`/`expected_result`/`linked_asset_type`+`linked_asset_id`/`generator_hint`), `AdvisorOutcome` (unique FK, 1:1), `AdvisorEffectivenessScore`, `AdvisorMemoryEvent`.
- Evidence: `DataSourceRef`, `belief/`+`*/grounding.py` provenance, `_confidence_cap`, INSUFFICIENT_EVIDENCE never fabricated.
- Creative CS1: `creative_project`/`creative_asset`/`creative_variant` (`ab_group_id`, `is_control`, `hypothesis`, `performance`, `source_kind`/`source_id`) — populated by `creative/service.py` + `video/` only.
- Approval: `AgentActionApproval` (fingerprint-bound, approve≠execute, LLM text display-only) + publishing approve≠publish.
- **New facts this milestone:** `generated_content` already has `recommendation_id` FK → `advisor_recommendations`, plus `campaign_id`/`strategy_id` **[VS]**; `generated_ads`/`generated_visuals`/`campaign_plans` do **not** carry `recommendation_id` **[VS]**; `video/tasks.py` creates `CreativeAsset(source_kind="video_render", source_id=render.id, variant_label="A", creative_project_id=…)` **[VS]**; `AdvisorOutcome.recommendation_id` is a **unique** FK (1:1 extension) **[VS]**.

---

## 4. Canonical asset identity decision (Decision A)

**Options evaluated:**

| | Option A: make `creative_asset` canonical for all generators | Option B: typed asset-reference `{kind,id}` **[REC]** | Option C: another canonical entity |
|---|---|---|---|
| Migration complexity | High — every executor must also write `creative_asset`; backfill all existing `generated_*` | **None** — reuse existing refs | Varies |
| Backward compatibility | Risky — dual-write + data migration | **Full** — additive | n/a |
| Existing data migration | Required (backfill) | **None** | n/a |
| API compatibility | Breaks/duplicates resource endpoints | **Preserved** (`GET /{resource}/{id}` unchanged) | n/a |
| Frontend compatibility | Rework asset retrieval | **Preserved** (poll+fetch unchanged) | n/a |
| Variant grouping | Native (CS1) | via `result_ref` + optional `creative_variant` | n/a |
| Performance attribution | Native (`creative_variant.performance`) | via `result_ref`/`creative_variant` | n/a |

**Recommendation — Option B [REC].** Define a **typed asset reference** mirroring the two patterns the codebase already uses — `GenerationJob.kind` + `result_content_id`, and `creative_asset.source_kind` + `source_id`:

```
result_ref = { kind: "content"|"ad"|"visual"|"campaign"|"strategy"|"creative_asset", id: UUID }
```

The recommendation points to the asset (not the asset to the recommendation), so **no per-table `recommendation_id` FK is needed** — which is good, because only `generated_content` has one today. `creative_asset`/`creative_variant` stay the canonical grouped-variant/video world and are referenced via `result_ref.kind="creative_asset"` when applicable. **Rationale:** zero migration, fully backward compatible, preserves tenant-scoped resource endpoints, and unifies both asset worlds behind one reference without a risky merge.

---

## 5. CreativeRecommendation Pydantic contract (Decision B)

Indicative contract (API/response shape; persistence in §9). Reuses existing vocabulary (`DataSourceRef`, advisor fields, `CreativeEvaluationVerdict`).

```python
RecommendationType = Literal["creative_result"]           # extensible later
Verdict = Literal["OK", "INSUFFICIENT_EVIDENCE"]
ImpactCategory = Literal["revenue", "lead", "customer", "time", "cost"]
ApprovalStatus = Literal["not_required", "pending", "approved", "rejected", "expired", "executed"]

class ResultRef(BaseModel):
    kind: Literal["content","ad","visual","campaign","strategy","creative_asset"]
    id: uuid.UUID

class VariantRef(BaseModel):
    result_ref: ResultRef
    variant_key: str            # stable path/index into output, OR a creative_variant.id (str)
    label: str | None = None

class CreativeRecommendation(BaseModel):
    # A. Identity & relationships (only real entities)
    id: uuid.UUID
    generation_job_id: uuid.UUID                 # -> generation_jobs (anchor)
    result_ref: ResultRef                        # -> generated_*/creative_asset
    advisor_recommendation_id: uuid.UUID | None  # -> advisor_recommendations (persistence, §9)
    business_objective_id: uuid.UUID | None      # -> growth_objective (if present on the job)
    campaign_id: uuid.UUID | None                # -> campaign_plans
    creative_project_id: uuid.UUID | None        # -> creative_project (grouped-variant case)
    # B. Recommendation (LLM-authored, DISPLAY)
    verdict: Verdict
    recommendation_type: RecommendationType = "creative_result"
    recommendation: str | None                   # omitted/None when INSUFFICIENT_EVIDENCE
    reason: str | None                           # <=140 chars (Constitution)
    next_action: NextAction | None               # {label, kind: select|edit|approve|publish}
    # C. Evidence & confidence (server-derived, GROUNDED)
    confidence: int | None                       # 0..100, evidence-capped; None if INSUFFICIENT_EVIDENCE
    confidence_reason: str | None
    evidence: list[DataSourceRef]                # id-referenced; >=1 required for verdict=OK
    evidence_source: Literal["provider_verified","local_only","none"] = "none"
    assumptions: list[str] = []
    limitations: list[str] = []                  # evidence_limitations
    # D. Expected outcome (grounded or explicitly assumption-based; NO fabricated numbers)
    expected_result: str | None                  # ranged/qualitative; omitted if unsupported
    business_impact: BusinessImpact | None       # {category: ImpactCategory, line: str}
    impact_metric: str | None                    # e.g. "leads" — qualitative unless grounded
    impact_horizon: str | None                   # e.g. "7–14 days"
    impact_basis: Literal["historical","benchmark","assumption","none"] = "none"
    # E. Variant recommendation (recommended != selected)
    recommended_variant: VariantRef | None       # AI suggestion
    selected_variant: VariantRef | None          # USER choice (set only by an authenticated user action)
    alternatives: list[VariantRef] = []
    variant_comparison_reason: str | None
    # F. Approval (reuse agent_action_approvals)
    human_approval_required: bool = True
    approval_status: ApprovalStatus = "not_required"
    approval_reference: uuid.UUID | None         # -> agent_action_approvals.id
    # G. Lifecycle
    status: Literal["draft","ready","superseded"] = "ready"
    version: int = 1
    created_at: datetime
    updated_at: datetime
    # expires_at: DEFERRED (recommendations are durable; evidence staleness handled at compute)
```

Design rules: **factual fields are server-derived and grounded**; **interpretive fields (recommendation/reason/expected_result) are LLM-authored, display-only, never authoritative** — identical to how `agent_action_approvals` treats LLM `reason`/`expected_effect`. `human_approval_required` is always `True` for consequential actions.

---

## 6. Field-by-field ownership & source mapping

| Field | Source of truth | Reuses | Label |
|---|---|---|---|
| `id` | new `creative_recommendation` row | — | [REC] |
| `generation_job_id` | `GenerationJob.id` | existing | [VS] |
| `result_ref` | `GenerationJob.kind` + `result_content_id` | existing convention | [REC] |
| `advisor_recommendation_id` | `advisor_recommendations.id` | existing | [REC] |
| `business_objective_id` | `growth_objective.id` (if job carries one) | existing | [INF] |
| `campaign_id` | `campaign_plans.id` | existing | [VS] |
| `creative_project_id` | `creative_project.id` (grouped case) | existing | [VS] |
| `recommendation`/`reason`/`next_action` | LLM (display) | advisor pattern | [REC] |
| `confidence`/`confidence_reason` | server, `_confidence_cap` | `advisor/intelligence.py` | [VS] |
| `evidence`/`evidence_source` | grounding + `DataSourceRef` | `belief/`+grounding | [VS] |
| `assumptions`/`limitations` | `CreativeEvaluationResponse` pattern | existing | [VS] |
| `expected_result`/`business_impact`/`impact_*` | grounded or assumption-tagged | advisor `expected_result`+`impact_category` | [REC] |
| `recommended_variant` | server (AI) | `creative_variant`/variant_key | [REC] |
| `selected_variant` | **user action only** | new selection action | [REC] |
| `alternatives` | server | `CreativeEvaluationResponse.alternatives` | [VS] |
| `human_approval_required`/`approval_status`/`approval_reference` | `agent_action_approvals` | existing | [VS] |
| shared persisted fields (confidence/evidence/expected_result/impact/asset-link) | `AdvisorRecommendation` | existing | [VS] |

---

## 7. Evidence & confidence semantics (Decision C)

**Verdicts:**
- **`OK`** — ≥1 valid, grounded evidence item (`DataSourceRef` resolving to real rows); confidence computed and **capped by `_confidence_cap`**; recommendation + expected_result may be shown.
- **`INSUFFICIENT_EVIDENCE`** — the system cannot ground a recommendation. The generated asset remains fully accessible; the system may describe *what* it generated; it **must not** invent a recommendation; `confidence`, `expected_result`, `business_impact`, `impact_*` are **omitted/None**; the UI shows the evidence limitation; publishing still requires the normal approval workflow.

**Validation rules (fail-closed → downgrade to INSUFFICIENT_EVIDENCE):**

| Case | Rule |
|---|---|
| 1. Missing evidence | `evidence == []` ⇒ INSUFFICIENT_EVIDENCE |
| 2. Stale evidence | evidence older than a freshness bound ⇒ exclude; if none fresh ⇒ INSUFFICIENT_EVIDENCE (reuse belief freshness) |
| 3. Fixture/simulated evidence | `evidence_source="local_only"`/`"none"` ⇒ cap confidence low + label; never "provider_verified" |
| 4. Conflicting evidence | surface as `limitations`; cap confidence; never average into a false certainty |
| 5. Missing business objective | `business_objective_id=None` allowed; omit objective-specific claims |
| 6. Insufficient performance history | no grounded `expected_result` numbers; `impact_basis="assumption"` or omit |
| 7. Unsupported numerical projections | **never fabricate** ROAS/CAC/CVR/revenue; qualitative only unless `impact_basis="historical"/"benchmark"` with a resolvable `DataSourceRef` |
| 8. Model-generated assumptions | go in `assumptions[]`, never in `evidence[]`; LLM confidence is **never** evidence |

Reuse `belief/grounding.py`, `_confidence_cap`, `evidence_source`, and the `AdvisorEmptyPlan`/`CreativeEvaluationResponse` INSUFFICIENT_EVIDENCE precedent.

---

## 8. Variant identity & selection architecture (Decision E)

- **Variant identity:** `{result_ref, variant_key}`. For generator list-field variants, `variant_key` is a **stable path/index** into the asset's `output` JSONB (e.g. `"cta_variants.2"`), assigned deterministically at read time — **no change to the generator response contract** (the lists already exist; we add a stable addressing convention). For grouped/CS1 variants, `variant_key` = `creative_variant.id`. **[REC] [APPROVAL for the convention]**
- **Generation-group identity:** `generation_job_id` (all variants of one submission share the job) and, for CS1, `creative_project.id` / `ab_group_id`.
- **Control vs alternatives:** CS1 `creative_variant.is_control`; for list-field variants, the generator's `primary` is control, `variants[]` are alternatives.
- **Recommended variant (AI):** `recommended_variant` on the recommendation (server-authored). **Selected variant (user):** `selected_variant`, set **only** by an authenticated user selection action — never inferred from the recommendation. Performance attributes to the **selected** variant via `creative_variant.performance` / `AdvisorOutcome` after publish.
- **Separation invariant:** recommendation → (user) selection → (user) approval → execution → performance. Each boundary is explicit; none implies the next.

---

## 9. Persistence architecture decision (Decision D)

**Option A** (extend `AdvisorRecommendation` with creative fields) vs **Option B** (1:1 extension record) **[REC]**:

| | A: extend AdvisorRecommendation | B: `creative_recommendation` 1:1 extension **[REC]** |
|---|---|---|
| Schema complexity | Adds creative-only columns to a generic table | One focused table |
| Existing advisor behavior | Risk of regressions in advisor queries | **Untouched** |
| Backward compatibility | Columns nullable but table churns | **Full** (additive sibling) |
| Tenant isolation | Inherits `TenantMixin` | Inherits `TenantMixin` (+ in RLS set like advisor) |
| Query efficiency | Wide generic table | Narrow creative table |
| Relationship ownership | Mixed | Clear creative ownership |
| Migration complexity | Alter existing table | New table (additive) |
| Precedent | — | **`AdvisorOutcome` already extends advisor_recommendations 1:1 (unique FK)** |

**Recommendation — Option B [REC] [APPROVAL].** Create `creative_recommendation` (TenantMixin, TimestampMixin) with a **unique FK `advisor_recommendation_id → advisor_recommendations(id) ON DELETE CASCADE`** (exact `AdvisorOutcome` pattern), plus `generation_job_id` (FK), `result_kind`/`result_id` (the typed ref — no cross-module ORM FK, matching the `creative_project`/billing boundary rule), `recommended_variant_key`/`selected_variant_key` (+ `selected_by_user_id`/`selected_at`), `verdict`, `evidence_source`, `impact_basis`, `alternatives`/`assumptions`/`limitations` (JSONB), `approval_reference` (FK `agent_action_approvals.id`, nullable), `status`/`version`. **No recommendation data is duplicated** — the shared contract (title/description/why/confidence/`data_used`/`expected_result`/`impact_category`/`linked_asset_id`/`generator_hint`) lives in the reused, **unchanged** `AdvisorRecommendation`. This is NOT a parallel recommendation system; it is an extension record following the codebase's own `AdvisorOutcome` precedent. Migration is additive and deferred to P0-5C.

---

## 10. API contract proposal (Decision §10 / 10)

**Source-of-truth rule [REC]:** the recommendation is served by a **dedicated endpoint** (authoritative) and also **optionally embedded** (snapshot) on the generation-result/job response for convenience; the dedicated endpoint is the source of truth.

- **Dedicated (authoritative):** `GET /api/v1/generation/{job_id}/recommendation` → `CreativeRecommendation | {verdict: INSUFFICIENT_EVIDENCE, ...}` (tenant-scoped; 404 cross-tenant; 200 with INSUFFICIENT_EVIDENCE when ungrounded; 204/empty while still computing).
- **Embedded (snapshot, backward compatible):** add an **optional** `recommendation: CreativeRecommendation | None` to `GenerationJobResponse` — **old clients ignore the new field** (Pydantic additive; no breaking change to `result_content_id`/`status`).
- **Variant comparison:** `GET /api/v1/generation/{job_id}/variants` → list of `VariantRef` + per-variant metadata + `recommended_variant`.
- **Variant selection (user):** `POST /api/v1/generation/{job_id}/select-variant` `{variant_key}` → sets `selected_variant` (authenticated, tenant-scoped, non-consequential; distinct from approval).
- **Recommendation status:** `GET …/recommendation` carries `status`/`approval_status`.
- **Approval handoff:** `POST /api/v1/agent-actions` (existing) created from the selected variant + result_ref; then existing `/approve` + publishing `/publish` — **no new approval endpoint**.

Existing generation submit/poll/fetch endpoints are unchanged.

---

## 11. End-to-end data flow

| # | Stage | Status |
|---|---|---|
| 1 | User submits creative brief | **Exists [VS]** |
| 2 | Backend creates generation job | **Exists [VS]** |
| 3 | Executor generates asset(s) | **Exists [VS]** |
| 4 | Assets/variants get stable refs | **New (P0-5C)** — `result_ref` + `variant_key` convention |
| 5 | Consultant retrieves business context + evidence | **Exists [VS]** (advisor/grounding) — **wire to generation (new)** |
| 6 | Recommendation generated + validated | **New (P0-5C)** — reuse advisor + fail-closed |
| 7 | Confidence capped by evidence | **Exists [VS]** (`_confidence_cap`) — apply to results (new) |
| 8 | Recommendation persisted | **New (P0-5C)** — `creative_recommendation` + reused `AdvisorRecommendation` |
| 9 | FE retrieves result + recommendation | **New (P0-5D)** — compose existing components |
| 10 | User compares variants | **New (P0-5D)** |
| 11 | User selects a variant | **New (P0-5C/D)** — select-variant action |
| 12 | User reviews + approves consequential action | **Exists [VS]** (`agent_action_approvals`) |
| 13 | Execution only after authorized approval | **Exists [VS]** |
| 14 | Actual performance collected | **Exists partially [VS]** (`creative_variant.performance`, analytics) |
| 15 | Advisor outcome/effectiveness feedback | **Exists [VS]** (`AdvisorOutcome`/`AdvisorEffectivenessScore`) — link selected variant (new) |

---

## 12. Human approval boundaries

Reuse only: **(1) AI recommendation** (`creative_recommendation`, advisory) → **(2) user selection** (`select-variant`, non-consequential) → **(3) user approval** (`agent_action_approvals.approve`) → **(4) execution** (`/execute`, publishing `/publish`) → **(5) performance** (`AdvisorOutcome`). `human_approval_required=True` always; LLM text display-only; `approval_reference` links the recommendation to the existing approval row. **No second approval mechanism.** A generated asset never implies permission to publish or spend.

---

## 13. Backward compatibility & migration strategy

- Existing jobs without a recommendation → `GET …/recommendation` returns INSUFFICIENT_EVIDENCE/empty; no backfill required.
- Previously generated assets → unchanged; retrievable as today; recommendation is optional/lazily computed.
- Existing `AdvisorRecommendation` rows → **untouched** (extension is a new sibling table).
- Existing `creative_variant` rows → referenced via `variant_key`; unchanged.
- Old frontend clients → ignore the optional embedded `recommendation` field; submit/poll/fetch unchanged.
- Partial generation failure → the asset persists; recommendation may be INSUFFICIENT_EVIDENCE.
- **Failed recommendation generation must never destroy a successful generation result** — recommendation compute is best-effort and isolated (mirrors metering's SAVEPOINT philosophy); the job stays `completed` with its asset.
- Regeneration/retry → a new recommendation `version`; prior marked `superseded`.
- Incremental rollout: all additive (new table + new endpoints + optional field); feature can ship dark.

---

## 14. Tenant isolation & security

- `creative_recommendation` carries `TenantMixin` (org + brand); all reads/writes tenant-scoped; add to the RLS policy set **dormant** (consistent with P0-4F.17E.6 — no activation).
- `result_ref` is validated against the caller's tenant before resolving an asset (no cross-tenant asset references).
- Variant selection requires an authenticated user in the asset's tenant; the backend is the trust boundary (no client authority).
- Approval reuses `agent_action_approvals` (no bypass; fingerprint-bound; real `decided_by_user_id`).
- No prompt/provider-secret leakage: recommendation stores only `DataSourceRef` (id + label + display value), never prompts, payloads, or keys — same discipline as the provider-op ledger and belief evidence.
- Production RLS stays dormant; no security settings changed.

---

## 15. PQC-01 roadmap tracking (separate workstream)

**PQC-01 — Post-Quantum Cryptography Readiness & Crypto-Agility Architecture** is recorded here as a **separate, future security workstream**, intentionally decoupled from P0-5 so it does not interfere with the product milestone. Prospective scope (not performed, not scheduled here): cryptographic inventory; **ML-KEM (FIPS 203)**, **ML-DSA (FIPS 204)**, **SLH-DSA (FIPS 205)**; TLS/infrastructure compatibility; key management & rotation; harvest-now-decrypt-later exposure; hybrid migration planning; cryptographic agility. **No PQC audit or implementation is done in P0-5B; DM Tool is NOT claimed to be quantum-resistant.** Tracked for a future dedicated milestone.

---

## 16. P0-5C implementation plan (concrete)

1. **Migration (additive) [APPROVAL]:** `creative_recommendation` table (unique FK → advisor_recommendations CASCADE; generation_job_id FK; result_kind/result_id; recommended/selected variant keys + selected_by/at; verdict/evidence_source/impact_basis; alternatives/assumptions/limitations JSONB; approval_reference FK; status/version; TenantMixin/TimestampMixin). Add to `ORG_SCOPED_TABLES` **dormant** + its RLS policy in the SAME migration (apply the P0-4F.17E.6 lesson). Revision id ≤32 chars.
2. **Schemas:** `CreativeRecommendation` + sub-models (reuse `DataSourceRef`); server-side validators enforcing the §7 fail-closed rules.
3. **Service:** a `creative_recommendation` builder that pulls business context + grounded evidence (reuse advisor/grounding + `_confidence_cap`), computes verdict, and persists via `AdvisorRecommendation` (shared) + the extension; best-effort + isolated so it never fails the generation.
4. **Variant addressing:** deterministic `variant_key` convention over `output`; `select-variant` action (authenticated, tenant-scoped).
5. **API:** dedicated `GET …/recommendation`, `…/variants`, `POST …/select-variant`; optional embedded field on `GenerationJobResponse`.
6. **Tests (disposable PG+Redis):** contract validation; INSUFFICIENT_EVIDENCE downgrade; evidence-capped confidence; recommended≠selected; selection≠approval; tenant isolation; recommendation-failure-does-not-break-generation; backward-compat (old client ignores field). Keep the 2,864-test baseline green; `alembic check` exit 0.

(Then P0-5D result experience; P0-5E approval/publish workflow; P0-5F e2e acceptance.)

---

## 17. Acceptance criteria (P0-5B)

Met: one canonical asset strategy recommended (Option B typed ref); one persistence strategy (Option B 1:1 extension); `CreativeRecommendation` fully specified; every field mapped to a source of truth (§6); evidence/confidence rules explicit (§7); INSUFFICIENT_EVIDENCE behavior explicit; recommended vs selected variants separate; selection/approval/execution separate; existing APIs backward compatible (additive); no parallel recommendation/approval system (extension + reuse, justified by `AdvisorOutcome` precedent); P0-5C scope concrete; PQC-01 recorded separately.

---

## 18. Risks & unresolved decisions

- **[APPROVAL]** New `creative_recommendation` table + RLS policy (additive migration, P0-5C).
- **[APPROVAL]** `variant_key` addressing convention for generator list-field variants (stable, must not break response contracts).
- **[DEFER]** Formal confidence calibration against `AdvisorOutcome` history (future; P0-5 uses evidence-capped + labeled).
- **[DEFER]** `expires_at` on recommendations (not needed now; staleness handled at compute).
- **[INF]** `business_objective_id` population depends on whether a job's `request_payload`/content row carries a `growth_objective`; confirm per-executor in P0-5C.
- **[NV]** Revoke-after-approve semantics on `agent_action_approvals` — confirm in P0-5E.
- Two asset worlds remain (bridged by `result_ref`); grouped-variant generators (ads/visuals) may later warrant CS1 `creative_variant` rows — decide per-executor in P0-5C, not globally.

---

## 19. Explicit exclusions

No implementation of P0-5C+; no schema/model/migration/API/frontend/env change; no new files beyond this report; no RLS activation; no quota/billing change; no deployment/production access; no dependency change; no commit/stage/push/merge; no PQC work.

---

## 20. Final Git & safety confirmation — **[VS]**

- Branch `feature/evidence-grounded-coach`; HEAD `bb749bd` (unchanged); **PR #2 OPEN/unmerged**; **0 staged**.
- Tracked-diff fingerprint `721c617d…` byte-identical to baseline — **no source/model/migration/frontend/API modified**; the only new file is this report.
- Six protected WIP files untouched; all prior reports preserved.
- No deployment, production access, RLS activation, quota/billing change, secret access, dependency change, or destructive git.
