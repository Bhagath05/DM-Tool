# CS-3.2 — Higgsfield-Class Creative Studio: Product & Architecture Blueprint

**Project:** DM Tool — Autonomous Growth Operating System
**Milestone:** CS-3.2 (READ-ONLY blueprint + provider research; no code/model/API/dep/migration/commit change)
**Date:** 2026-12-17
**Branch:** `feature/creative-studio-cs3-image-mvp` @ `27d46c0`
**Benchmark:** Higgsfield AI (functional benchmark only — not a source to copy implementation/branding/UI)

**Evidence tags:** **[CODE]** verified in this repo · **[DOCS]** provider official docs (web) · **[WEB]** secondary/marketing source (treat as unverified) · **[NEEDS-VERIFY]** access-gated / not confirmed · **[DECISION]** needs your approval.

> **Honesty note on current state.** This blueprint is read-only. Since the task's "current blockers" list was written, **CS-3.1.3 resolved the `gpt-image-1` retirement**: the gateway now targets **`gpt-image-2.6-sunburst`** and the **real success path was verified** (2 authorized paid generations stored + retrieved, 1,492 tokens each, honest cost). The gateway is still image-only; Veo/slideshow/TTS are still not wired into the gateway; jobs/assets are still not unified. This document plans the rest.

---

## 1. Product vision & functional benchmark

**Vision.** Creative Studio is the production arm of DM Tool's growth loop, not a bag of generation APIs. It must close the chain:

```
Business Brain → Creative Intelligence → Generation → Editing → Evaluation → Approval → Campaigns → Performance Learning
```

Every asset is born from a business objective (Growth Objective), generated through an explainable multi-model gateway, edited as an immutable-revision layer document, evaluated against the brief (evidence-only, never fabricated quality claims), **human-approved** before any consequential publish, attached to a campaign, and fed back by performance so the next generation starts smarter.

**Functional benchmark (Higgsfield, publicly documented) [WEB]:** Soul (photorealistic image + character consistency via "Soul ID"), **Cinema Studio** (cinematic video, 21:9, per-shot camera control, ~8–10s clips → multi-shot), **Marketing Studio** (ads/UGC/product creative from a product image or URL; underlying models vary — Seedance 2.0 / Kling 3.0 4K), **Canvas** (repeatable visual workflows), and multi-model image (Nano Banana, Soul, FLUX, GPT Image, Seedream). **Key insight:** Higgsfield is an **orchestration layer over many third-party models** — its in-product model availability does **not** imply those models are reachable through their original provider's public API. DM Tool mirrors the *orchestration* idea on top of the **existing CS-1 gateway**, integrating only models we can access directly and verifiably.

---

## 2. Feature comparison matrix

| Capability | Higgsfield (benchmark) [WEB] | DM Tool today [CODE] | Target (this blueprint) |
|---|---|---|---|
| Multi-provider image | ✓ (NB, Soul, FLUX, GPT Image, Seedream) | GPT Image 2.6 only (1 verified) | Multi-provider via registry (OpenAI + Nano Banana) |
| Conversational / inpaint edit | ✓ | Layered editor + NL edit (design layer) | Promote to gateway edit ops + inpaint |
| Reference / character consistency | Soul ID | `brand_kit`, `creative_asset` refs | Brand & Character Intelligence (§10) |
| Text/Image→Video | ✓ (Seedance/Kling/Veo) | Veo (real, retired ID), slideshow (both gated, not in gateway) | Cinema Studio (§7) |
| Multi-shot scenes / camera | ✓ | — | Cinema Studio scene graph |
| Audio / dialogue / TTS | ✓ | OpenAI TTS (real, not in gateway); ElevenLabs = config only (no adapter) | Audio in gateway (§7) |
| Ads from URL/image, UGC | Marketing Studio | — (campaigns plan exists) | Marketing Studio (§8) |
| Node/canvas multi-model workflows | Canvas | — | Creative Canvas (§9) |
| Model selection + explainable routing | ✓ | **auto/manual/compare + explanation** | Extend across modalities |
| Evaluation vs brief | partial | advisor recommendation (evidence-grounded) | Creative Intelligence (§6 of req.) |
| Human approval before publish | — | **approval ⟂ execution, separate reviewer** [CODE] | Preserve as invariant |
| Versioned, editable asset | — | immutable `creative_design_revision` | Preserve as invariant |

DM Tool's **differentiators** (approval governance + immutable revisions + evidence-only evaluation + Business-Brain grounding) are things the benchmark does not emphasize — they are kept as platform laws.

---

## 3. Existing reusable implementation inventory — [CODE]

**Reuse-first; nothing here is rebuilt.**

| Component | Path | Reuse role |
|---|---|---|
| CS-1 generation gateway | `modules/creative/gateway/` (registry, selection, executor, service, router, `creative_generation_job`/0083) | The one generation entry; add executors + registry entries |
| Capability registry | `gateway/registry.py` (`ModelCapability`: modality, aspect, resolution, duration, ref-image, cost, verified, unavailable_reason) | Add models/modalities declaratively |
| Explainable routing | `gateway/selection.py` (auto/manual/compare + human reason) | Extend to video/audio |
| Layered editor + immutable revisions | `modules/creative/design/` + `components/studio/editor/*`; `apply_revision` | Editing surface for all modalities |
| Image adapter | `providers/images/openai.py` (gpt-image-2.6-sunburst) + `providers/images/registry.py` | Pattern for new image providers |
| Video adapters | `modules/video/providers/{veo,slideshow,stub}` + `tts/{openai,stub}` | Real adapters to promote into the gateway |
| Advisor recommendation → approval | `modules/advisor/creative_recommendation_*`, `modules/agent_actions/` | Creative Intelligence + human approval |
| Campaigns | `modules/campaigns/` (`/campaigns` planner) | Campaign hand-off target |
| Storage | `modules/creative/storage/` (`S3Backend` S3/R2, `signed_url`, `validation`, fail-loud) | Durable media + signed retrieval |
| Cost/usage | `modules/creative/cost.py` + `creative_cost_event`; `billing/reservation.py` (UsageEvent/QuotaReservation) | Cost + quota |
| Brand kit | `creative/models.py::brand_kit`, `creative_asset`, `creative_variant`, `creative_export` | Brand & character refs |
| Generic async jobs | `modules/generation/` (`generation_jobs`/0084, ARQ, provider-op ledger, idempotency) | Target of CS-7 unification + async video jobs |

---

## 4. Provider / API integration matrix — [DOCS]/[WEB]

> **Do not treat these as final.** Model IDs carry date suffixes and change; confirm each in the provider console before integration. Prices are from provider or secondary sources and are **[NEEDS-VERIFY]**. "Accessible to us" means reachable via the provider's own public API with our own key — independent of Higgsfield.

### Image
| Model (family) | Official ID(s) | API / platform | Modalities | Edit / ref | Res / aspect | Async | Auth | Pricing | Notes |
|---|---|---|---|---|---|---|---|---|---|
| **OpenAI GPT Image** | `gpt-image-2.6-sunburst` (current); `gpt-image-2`, `-2.5-*`, `-2.6-flare` | OpenAI `POST /v1/images/generations` [DOCS] | T2I (+edits endpoint) | ref via `/v1/images/edits` | 1024² + WxH (÷16, 1:3–3:1); ≤3840×2160 (exp.) | sync | `OPENAI_API_KEY` | **token-priced**, usage inline; rate not in API ref [NEEDS-VERIFY] | **Integrated + verified (CS-3.1.3).** `gpt-image-1` shut down 2026-10-23 |
| **Google Nano Banana** | `gemini-nano-banana-2.1` (newest); `gemini-3.1-flash-image` (NB2), `gemini-3.1-flash-lite-image`, `gemini-3-pro-image` (Pro), `gemini-2.5-flash-image` (legacy) | Gemini API (ai.google.dev) **and** Vertex AI — **ID scheme differs per platform** [DOCS] | T2I + strong editing/multi-image | ✓ (reference + conversational edit) | [NEEDS-VERIFY] per model page | sync (Gemini API) | Gemini API key **or** Vertex (GCP project + ADC) | [NEEDS-VERIFY] | **Not integrated.** Strongest for editing/character; a new adapter |

### Video
| Model | Official ID(s) | API / platform | Modalities | Ref / control | Duration / res | Async | Auth | Pricing | Notes |
|---|---|---|---|---|---|---|---|---|---|
| **Google Veo** | `veo-3.0-generate-001` (**discontinued 2026-04-02**), `veo-3.0-*-preview`; **Veo 3.1** `-001` Standard/Fast (GA, retire ≥2026-11-17) [WEB] | Gemini API + Vertex AI [DOCS] | T2V, I2V, audio | camera/scene | ≤8s (3.0); 720p/1080p/4K (3.1) | **async** | Gemini key / Vertex | Veo 3.1 Std ~$0.40/s (720p/1080p), $0.60/s 4K; Fast $0.10–0.30/s [WEB][NEEDS-VERIFY] | **Repo adapter targets the RETIRED `veo-3.0-generate-001`** — must bump to Veo 3.1 (same class of defect as gpt-image-1) |
| **ByteDance Seedance** | `dreamina-seedance-2-5-260628` (2.5), `dreamina-seedance-2-0` [DOCS] | **BytePlus ModelArk** `POST /contents/generations/tasks` → poll task; base `ark.ap-southeast.bytepluses.com/api/v3` [DOCS]; China via Volcano Engine | T2V, I2V, text+video, audio-video sync | first/last frame, multi-reference | [NEEDS-VERIFY] | **async (task + poll)** | `ARK_API_KEY` | [NEEDS-VERIFY] | **Not integrated.** New provider + async job seam; confirm ID in console + region/ToS |
| **Slideshow (local)** | n/a (ffmpeg) | in-repo | I2V (images→video) | — | 720p, ≤60s | job | — | $0 | **Real, not in gateway** — zero-cost fallback |

### Audio
| Model | Official ID(s) | API | Modality | Commercial | Pricing | Notes |
|---|---|---|---|---|---|---|
| **OpenAI TTS** | (OpenAI `/v1/audio/speech`) | OpenAI | TTS | ✓ | per-char/token [NEEDS-VERIFY] | **Real adapter in repo, not in gateway** |
| **ElevenLabs** | `eleven_v4` / `eleven_v3` (flagship varies by snapshot); IDs via `/v1/models` [DOCS] | ElevenLabs | TTS/voice | **paid plans only** [DOCS] | ~1 credit/char [WEB] | **Config option only — no adapter in repo**; commercial rights need a paid plan |

**Access caveat (task-mandated):** several models shown in Higgsfield (Kling, Seedream, FLUX, Soul) are **not** assumed accessible via a direct public API here; they are **out of scope** until an official, authenticated API path is verified. We integrate only OpenAI (done), Nano Banana, Veo 3.1, Seedance (async), and the existing TTS adapters.

---

## 5. Architecture & data-flow

```
Business Brain / Growth Objective
        │  (brief: objective, audience, brand, platform)
        ▼
Creative Intelligence  ── recommends modality+model, explains, estimates cost/latency, evaluates (evidence-only)
        │
        ▼
CS-1 GATEWAY (one entry; reuse)
  Registry(ModelCapability: image|video|audio) ─► Selection(auto|manual|compare, explainable)
        │                                               │
        ▼                                               ▼
  Quota pre-reserve (UsageEvent/QuotaReservation) ── Executor dispatch by (provider, task)
        │                         image→OpenAI/Nano Banana (sync) · video→Veo3.1/Seedance (ASYNC task) · audio→TTS
        ▼
  Async job lifecycle (generation_jobs/ARQ, provider-op ledger, idempotency, retries)  ◄── CS-7 unifies 0083→0084
        │
        ▼
  Storage (S3/R2, tenant-keyed, signed URL)  +  Real usage/cost recorded (never client input)
        │
        ▼
  Editable layer document (creative_design) ── immutable revisions ── editor (image/video/audio nodes)
        │
        ▼
  Evaluation vs brief (advisor, evidence-only) ─► Creative Recommendation
        │
        ▼
  HUMAN APPROVAL (separate reviewer; approval ⟂ execution)  ── mandatory for consequential publish
        │
        ▼
  Campaign hand-off (creative_project.campaign_id) ─► Publishing (platform credentials)
        │
        ▼
  Performance Learning ─► feeds the next brief
```

**Invariants preserved:** one gateway; capability registry; explainable auto/manual/compare; async + reliable retries; **no silent model downgrade** (fail or ask, never substitute); tenant isolation + RBAC + quota on every path; **human approval before publish**; immutable revisions; real usage/cost only.

---

## 6. Image Studio design

- **Providers:** OpenAI GPT Image 2.6 Sunburst (done) + **Nano Banana** adapter (`gemini-nano-banana-2.1`) via a new `providers/images/` implementation behind the existing `ImageProvider` seam + registry entry. This makes **Compare** real (≥2 verified image models).
- **Editing:** promote the existing design-layer NL edit + composers into gateway "edit" tasks; **inpainting / object replacement** via Nano Banana's edit/reference capability (and OpenAI `/v1/images/edits`). All edits go through `apply_revision` (immutable).
- **Product photography / reference:** reference-image input (brand product shots from `creative_asset`/`brand_kit`); high-res via the provider's max supported size ([NEEDS-VERIFY] per model).
- **Routing:** Auto recommends by objective (e.g., text-heavy ad → a model with strong text rendering), explained in plain language; Manual lists only verified models; Compare runs ≥2 and shows real cost/usage + latency side-by-side.

## 7. Cinema Studio design

- **Providers:** **Veo 3.1** (`-001` Standard/Fast — bump off the retired 3.0 ID) + **Seedance** (BytePlus ModelArk, **async task+poll**) + **slideshow** (zero-cost fallback), each a verified registry entry with real duration/res/aspect metadata.
- **Async job lifecycle (required):** video is long-running and **must not** run inline like the current sync image path. Reuse `generation_jobs`/ARQ (202 + poll), provider-operation ledger + idempotency + bounded retries; poll provider task IDs (Seedance) or operation handles (Veo).
- **Multi-shot scenes + camera/lighting:** a scene graph of shots (each a job) with per-shot prompt/camera/duration; **character consistency** via reference images (§10); **scene extension** by chaining shots. Audio/dialogue where the provider supports it (Veo audio; Seedance audio-video sync) else TTS overlay.
- **Cost guardrails:** video is the dominant variable cost (Veo ~$0.40/s [NEEDS-VERIFY]); enforce per-plan ceilings + quota pre-reservation before dispatch.

## 8. Marketing Studio design

- **Inputs:** product **URL** (scrape product imagery/copy via existing SSRF-safe fetch) or product **image** (`creative_asset`).
- **Outputs:** static ads + **UGC-style** and **product-demo** short videos + promotional video, generated as gateway jobs; **multiple ad variations** via Compare / batch.
- **Campaign-specific:** every asset is FK-linked to a Growth Objective + campaign; copy grounded in Business Brain (no invented claims); **human approval** before any publish.
- **Reuse:** the `/campaigns` planner for sequencing + the advisor recommendation/approval pipeline; no new publishing path.

## 9. Creative Canvas design

- **Node-based workflow:** nodes = {image-gen, image-edit, video-gen, audio-gen, compose, approve} wired into a DAG; each node run is a **tracked gateway job** (reuse the job + ledger). Edges pass asset refs (storage keys / design ids).
- **Templates:** a workflow template is a saved DAG (brand/objective-parameterized) — **no industry branches** (Constitution LAW 2); templates are generated/saved pipelines, not a curated catalog.
- **Repeatable pipelines:** re-run a template against a new objective/brand; every run is tenant-scoped, quota-accounted, and lands assets as editable revisions. **Human approval remains the gate** before publish nodes.
- **Scope note:** Canvas is the largest new surface — a **post-MVP** build on top of the unified gateway (§13).

## 10. Brand & Character Intelligence design

- **Reusable brand profiles:** extend `brand_kit` (palette, logo, tone, fonts) as first-class generation context passed to every adapter prompt.
- **Product references:** `creative_asset` rows (tenant-owned) used as reference images for product photography/ads.
- **Consistent AI characters:** a `character_reference` concept (reference image set + identity prompt) persisted per brand, passed to models that support reference/character consistency (Nano Banana editing, Veo/Seedance reference frames). Benchmarked against Higgsfield's "Soul ID" — our version is reference-image-driven and brand-scoped.
- **Shared across campaigns:** brand/product/character refs are brand-scoped and reusable across objectives — never cross-tenant.

---

## 11. Security, tenancy & quota requirements — [CODE]

- **Tenant isolation:** every job/asset/reference FK-carries `organization_id` + `brand_id`; all reads filter by both (no `user_id`-only). DB RLS registry already lists the creative tables (enable in CS-7/deploy).
- **RBAC:** `content.read` to view, `content.create` to generate, approval requires a **separate reviewer** with the right permission; `studio_enabled` gate (409) per environment.
- **Quota:** **pre-reserve** before dispatch via `billing/reservation.py` (advisory-lock, no over-reserve); release on definitive failure; **align gateway cost accounting (`creative_cost_event`) with `UsageEvent`/quota** (currently separate — a CS-7 task). Enforce per-plan ceilings (critical for video).
- **Usage/cost truth:** record only provider-reported usage (tokens/seconds); **never trust client-supplied cost**; show estimate vs actual distinctly; no fabricated price (token/sec-priced models surface usage when no rate is configured).
- **Signed URLs:** short-lived, HMAC (local) / presigned (S3); raw keys never public; the CS-3.1.3 `mediaUrl()` fix resolves relative URLs to the API origin.
- **Human approval:** mandatory for consequential publishing; approval ⟂ execution preserved.

---

## 12. Provider cost & access risks

| Risk | Detail | Mitigation |
|---|---|---|
| **Model retirement** | `gpt-image-1` shut down (fixed); **`veo-3.0-generate-001` discontinued 2026-04-02** and still referenced in the repo adapter | Registry `verified`+`unavailable_reason`; a startup/CI check that the configured model IDs are live via each provider's model-list endpoint; bump Veo to 3.1 |
| **Token/sec pricing unknown** | OpenAI image + Veo/Seedance pricing not in API refs / secondary only [NEEDS-VERIFY] | Capture real usage; show usage not fabricated dollars until a rate is configured; per-plan ceilings |
| **Video cost explosion** | Veo ~$0.40/s; batch/compare multiplies it | Quota pre-reservation + hard ceilings + default to Fast/slideshow; never auto-run Compare on video without confirmation |
| **Async + retention** | Veo/Seedance are async; Veo stores output ~48h [WEB] | Persist to our storage immediately on completion; idempotent task polling; bounded retries |
| **Access/ToS/region** | BytePlus ModelArk is region-specific (SEA base URL; China = Volcano Engine); commercial-use + geo terms vary; ElevenLabs commercial needs paid plan | Legal/ToS review per provider [DECISION]; store keys as env secrets only; confirm commercial rights before launch |
| **Higgsfield ≠ provider API** | Models in Higgsfield (Kling, Seedream, FLUX, Soul) may have no direct public API | Integrate only verified direct-API providers; others deferred until an official path exists |
| **Credential sprawl** | Multiple provider keys (OpenAI, Gemini/Vertex, ARK, ElevenLabs) | Encrypted env secrets; boot-guard required keys per enabled model; never in code/logs |

---

## 13. Dependency-aware milestone roadmap

Each builds on the prior; reuse-first; no parallel generation system.

- **CS-4 — Image multi-provider + real Compare.** Add the **Nano Banana** adapter + registry entry; make Compare functional (≥2 verified image models); gateway inpaint/edit tasks; live-provider smoke tests (disposable keys). *(Depends on CS-3/3.1.3 — done.)*
- **CS-5 — Cinema Studio (async video).** Promote Veo **3.1** + Seedance (async task+poll) + slideshow into the gateway via `generation_jobs`/ARQ (202+poll), provider-op ledger, cost ceilings; video frontend (duration/aspect/ref). *(Depends on CS-4 registry + async seam.)*
- **CS-6 — Audio in the gateway.** Add `audio.generate` task; wire OpenAI TTS (verified) + implement the **ElevenLabs** adapter (paid-plan gated); voiceover attach to video. *(Depends on CS-5 pipeline.)*
- **CS-7 — Unification + quota + provenance.** Migrate `creative_generation_job`→`generation_jobs`; align `creative_cost_event`↔`UsageEvent`/quota (enables pre-reservation across the gateway); **gateway→creative_asset→creative_design bridge** (unlocks open-in-editor + approval hand-off from gateway results); end-to-end provenance. *(Prerequisite for the editor/approval hand-offs deferred in CS-3.)*
- **CS-8 — Brand & Character Intelligence.** `character_reference` + brand-aware prompting across adapters; shared refs. *(Depends on CS-4/5 reference support.)*
- **CS-9 — Marketing Studio.** Ads/UGC/product-demo from URL/image; variations; campaign-specific generation. *(Depends on CS-4/5/8 + approval + campaigns.)*
- **CS-10 — Creative Canvas.** Node DAG workflows, templates, repeatable pipelines over the unified gateway. *(Depends on CS-7 job model + CS-4/5/6 nodes.)*
- **CS-11 — Performance Learning loop.** Feed campaign performance back into Creative Intelligence recommendations (evidence-only).

Cross-cutting: a **model-liveness check** (guard against retired IDs) and **cost-ceiling enforcement** land early (CS-4/5).

---

## 14. Launch-critical vs post-MVP

| Tier | Items |
|---|---|
| **Launch-critical (MVP)** | Image generation (OpenAI — done) + storage + signed retrieval + provenance + **human approval** + campaign link; object storage + keys + `studio_enabled` configured; model-liveness guard; quota ceilings. |
| **Strongly recommended for a credible MVP** | Second image provider (Nano Banana) → real Compare; quota pre-reservation; gateway→editor/approval bridge (CS-7 slice). |
| **Post-MVP** | Cinema Studio (video), Audio, Marketing Studio, Brand & Character Intelligence, Creative Canvas, Performance Learning. |
| **External-dependency gated** | Veo/Seedance/ElevenLabs access + commercial ToS; provider pricing confirmation; social-platform publishing (platform app review). |
| **Explicitly out of scope** | Any model only reachable inside Higgsfield (Kling/Seedream/FLUX/Soul) with no verified direct public API. |

---

## 15. Acceptance criteria (per milestone)

- **CS-4:** a second image provider is a **registry declaration** (no executor branching); a live-provider smoke test passes on a disposable key; **Compare** returns ≥2 real results with real per-model usage/latency; inpaint/edit routes through `apply_revision`; tenant/RBAC/quota tests pass.
- **CS-5:** Veo **3.1** + Seedance run as **async** gateway jobs (202+poll, ledger, bounded retries, no silent downgrade); duration/aspect/cost-ceiling enforced; assets persisted to storage with signed retrieval; a live smoke test (≤ authorized paid calls) succeeds; no regression to the image path.
- **CS-6:** `audio.generate` in the registry; OpenAI TTS verified; ElevenLabs adapter behind a paid-plan key with graceful fallback; voiceover attaches to a video design; tests.
- **CS-7:** one job model (or a documented clean split); `creative_cost_event`↔`UsageEvent` aligned (pre-reservation works via the gateway); **a gateway image can be opened in the editor and sent through approval**; provenance chain queryable; migration verified up/down on disposable PG.
- **CS-8:** reusable brand/product/character refs are brand-scoped, passed to supporting models, and demonstrably improve consistency (evidence-only, no fabricated quality claims); never cross-tenant.
- **CS-9:** an ad is generated from a product URL/image, yields ≥N variations, is campaign-linked, Business-Brain-grounded (no invented claims), and requires human approval before publish.
- **CS-10:** a Canvas DAG runs multiple tracked jobs across modalities, saves/re-runs as a template, lands editable revisions, tenant-scoped + quota-accounted, with approval gating publish nodes.
- **Global:** no silent model downgrade; real usage/cost only; human approval mandatory for consequential publishing; tenant isolation + RBAC + quota on every path; immutable revisions preserved; no second generation system introduced.

---

## 16. Git & safety — [EXECUTED]

- **READ-ONLY.** No application code, provider model, migration, dependency, or config changed. No paid API call made for this milestone (provider facts are from docs/web research). No commit/push/merge/deploy.
- Branches unchanged: `main` `c3aa58e`, `release/p0-7-integration` `fe35799`, `feature/evidence-grounded-coach` `bb749bd`; `feature/creative-studio-cs3-image-mvp` @ `27d46c0`. **PR #2 & PR #3 untouched.**
- No credentials exposed. Model IDs/endpoints are cited from provider docs; none invented; unverified items are tagged `[NEEDS-VERIFY]`.
- This milestone writes **only** this report (not committed).

### Sources (provider research)
- OpenAI Images API reference (fetched in CS-3.1.3).
- Google Nano Banana / Gemini image: ai.google.dev/gemini-api/docs/nanobanana; docs.cloud.google.com Vertex AI "Gemini 3.1 Flash Image", "Gemini 3 Pro Image".
- ByteDance Seedance: docs.byteplus.com ModelArk "create-video-generation-task-api" + tutorial.
- Google Veo: developers.googleblog.com "Veo 3 now available in the Gemini API"; docs.cloud.google.com Vertex AI Veo 3.0; wavespeed.ai Veo 3 pricing (secondary).
- ElevenLabs: elevenlabs.io/docs/models, /pricing/api.
- Higgsfield (benchmark): higgsfield.ai (ai-image, ai-video, Cinema/Marketing Studio blog pages) — marketing content, treated as unverified.

**Stopping after the report. Awaiting approval before any CS-4+ implementation.**

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
