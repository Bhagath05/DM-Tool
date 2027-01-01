"""P0-2D — campaign-plan generation moved to the ARQ worker, verified end-to-end.

REAL Postgres + REAL Redis + a REAL in-process arq worker (no mocked queue).
Skips when either backend is unreachable. Reuses the content/ads/visuals shared
fixtures. Only the LLM (`generate_campaign`) is stubbed — the real service,
executor, runner, billing and audit run against the real DB.

Campaign generation is a SINGLE LLM call that persists ONE `CampaignPlan` row
(a plan of day-briefs). It does NOT fan out to content/ads/visuals, so there are
no child jobs. A day-count mismatch is TERMINAL (no automatic retry); every other
failure keeps the bounded ARQ retry budget. The synchronous `generate()` is
preserved for the bundles orchestrator.
"""

from __future__ import annotations

# Shared real-stack fixtures (seeded, pool) are imported and reused as test
# parameters — the standard pytest pattern that ruff flags as F811 (parameter
# "redefines" the import).
# ruff: noqa: F811
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from aicmo.modules.generation import service as gen_service
from aicmo.modules.generation.models import STATUS_COMPLETED, STATUS_FAILED, GenerationJob
from aicmo.queue.enqueue import enqueue_tenant_job
from tests.generation.test_content_async_pg import (  # noqa: F401
    SessionLocal,
    _count,
    _create_job,
    _ctx,
    _exec,
    _exec_catch,
    _run_burst,
    _seed_profile,
    _set_status,
    _utcnow_iso,
    pool,
    requires_stack,
    seeded,
)

CAMPAIGN_KIND = "campaign"


def _base_payload(duration_days: int = 7, platforms: list[str] | None = None) -> dict:
    return {
        "campaign_type": "product_launch",
        "duration_days": duration_days,
        "platforms": platforms or ["instagram"],
        "goal": "more sales",
    }


def _fake_envelope() -> dict:
    """A valid CampaignStrategyEnvelope-shaped dict (what the generator splits
    out of the model payload and the service stores in `strategy` JSONB)."""
    return {
        "strategy": {
            "campaign_theme": "Launch week",
            "audience_focus": "SMB owners who want growth",
            "funnel_strategy": "awareness → consideration → conversion",
            "posting_cadence": "daily on instagram",
            "cta_progression": "soft asks → hard ask",
            "success_signals": ["reach", "save rate"],
        },
        "platforms": [
            {"platform": "instagram", "role": "primary", "rationale": "best reach"}
        ],
        "visual_direction": {
            "aesthetic": "clean editorial",
            "palette_direction": "warm muted earth tones with one accent",
            "typography_direction": "editorial serif headlines, sans body",
        },
        "sequence": [
            {
                "phase_name": "Awareness build",
                "day_range": "Days 1-3",
                "objective": "maximise reach",
                "primary_metric": "reach",
            }
        ],
    }


def _fake_days(n: int):
    from aicmo.modules.campaigns.schemas import CalendarDay

    return [
        CalendarDay(
            day=i + 1,
            platform="instagram",
            content_type="social_post",
            objective="awareness",
            hook="a hook",
            cta="Learn more",
            visual_direction_summary="a one-paragraph brief",
            recommended_ad_support="none",
            rationale="why this slot exists",
        )
        for i in range(n)
    ]


def _stub_campaign_llm(monkeypatch, *, duration_days: int = 7, mode: str = "ok") -> dict:
    """Stub ONLY `generate_campaign` (the single LLM call). Returns a counter so a
    test can prove how many times the provider was actually invoked.

    mode="ok"       → returns a valid (envelope, days, in_tok, out_tok) tuple.
    mode="mismatch" → raises CampaignDayCountMismatch (deterministic → terminal).
    mode="transient"→ raises RuntimeError (retryable transient failure).
    """
    from aicmo.modules.campaigns import service as campaigns_service
    from aicmo.modules.campaigns.generator import CampaignDayCountMismatch

    calls = {"n": 0}

    async def fake(**kwargs):
        calls["n"] += 1
        if mode == "transient":
            raise RuntimeError("transient-INTENTIONAL")
        if mode == "mismatch":
            raise CampaignDayCountMismatch(
                f"Model returned {duration_days - 1} days, expected {duration_days}"
            )
        return (_fake_envelope(), _fake_days(duration_days), 100, 200)

    monkeypatch.setattr(campaigns_service, "generate_campaign", fake)
    return calls


async def _campaign_count(brand_id) -> int:
    return await _count("campaign_plans", brand_id)


# ---------------------------------------------------------------------
#  Happy path: submit → enqueue → worker → completed
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_submit_enqueue_worker_completed(seeded, pool, monkeypatch):
    """Real enqueue → real burst worker → completed job + persisted CampaignPlan,
    fetchable by result_content_id (GET compatibility)."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_campaign_llm(monkeypatch, duration_days=7)

    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    enq = await enqueue_tenant_job(
        pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}"
    )
    assert enq is not None
    await _run_burst()

    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED, j.error_message
        assert j.result_summary["campaign_type"] == "product_launch"
        row = (
            await s.execute(
                text("SELECT brand_id, duration_days FROM campaign_plans WHERE id=:i"),
                {"i": j.result_content_id},
            )
        ).first()
        assert row is not None and row.brand_id == ctx.brand_id
        assert row.duration_days == 7
    assert llm["n"] == 1


@requires_stack
@pytest.mark.asyncio
async def test_exactly_one_usage_event_on_success(seeded, pool, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, duration_days=14)
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(14))
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    assert await _count("usage_event", ctx.brand_id) == 1


@requires_stack
@pytest.mark.asyncio
async def test_atomic_persistence_plan_audit_usage_job(seeded, monkeypatch):
    """CampaignPlan + AI-audit row + one usage event + completed job all commit
    together."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, duration_days=7)
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    assert await _campaign_count(ctx.brand_id) == 1
    assert await _count("ai_audit_events", ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED and j.result_content_id is not None


@requires_stack
@pytest.mark.asyncio
async def test_response_and_share_url_compat(seeded, monkeypatch):
    """The completed campaign, fetched the way the GET endpoint does
    (service.get_one), returns the unchanged CampaignPlanResponse shape —
    calendar round-trips at the right length, the strategy envelope validates,
    and share_urls is present (empty without a landing page)."""
    from aicmo.modules.campaigns import service as campaigns_service

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, duration_days=7)
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED

    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        resp = await campaigns_service.get_one(
            s, tenant=ctx, campaign_id=j.result_content_id
        )
    assert len(resp.calendar) == 7
    assert resp.strategy.strategy.campaign_theme == "Launch week"
    assert resp.strategy.platforms[0].platform == "instagram"
    assert isinstance(resp.share_urls, dict)  # per-day builder ran; {} w/o landing page


# ---------------------------------------------------------------------
#  Failure semantics
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_llm_failure_zero_usage_no_partial(seeded, monkeypatch):
    """A transient LLM failure fails the job and persists NO plan / usage."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, mode="transient")
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    assert (await _exec_catch(ctx, jid))["status"] == "raised"  # re-raised → ARQ retries
    assert await _campaign_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED


@requires_stack
@pytest.mark.asyncio
async def test_day_count_mismatch_is_terminal_one_llm_call(seeded, monkeypatch):
    """A day-count mismatch is TERMINAL: the runner records FAILED and returns
    (no re-raise) so ARQ does NOT retry — exactly one LLM call, no partial work,
    distinctly classified."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_campaign_llm(monkeypatch, duration_days=7, mode="mismatch")
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))

    res = await _exec(ctx, jid)  # terminal → RETURNS, never raises
    assert res["status"] == STATUS_FAILED
    assert res["reason"] == "terminal"
    assert res["category"] == "CampaignPlanIncompleteError"
    assert llm["n"] == 1  # NOT retried
    assert await _campaign_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "CampaignPlanIncompleteError"
        assert j.error_message and "incomplete plan" in j.error_message


@requires_stack
@pytest.mark.asyncio
async def test_transient_failure_is_reraised_not_terminal(seeded, monkeypatch):
    """An ordinary (non-terminal) failure is RE-RAISED (handed to ARQ's
    failure/retry machinery), in contrast to a terminal failure which the runner
    SWALLOWS (returns). _exec_catch observes the re-raise as {'status': 'raised'};
    the job is recorded FAILED with no partial plan/usage."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_campaign_llm(monkeypatch, mode="transient")
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    assert (await _exec_catch(ctx, jid))["status"] == "raised"  # re-raised, not terminal
    assert llm["n"] == 1
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "RuntimeError"  # NOT classified terminal
    assert await _campaign_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0


@requires_stack
@pytest.mark.asyncio
async def test_transient_failure_through_worker_no_autoretry(seeded, pool, monkeypatch):
    """Through the REAL burst worker a transient failure ends the job FAILED with
    no partial plan/usage. ARQ auto-retries only an explicit ``arq.Retry`` (and
    bounds it by max_tries) — not an arbitrary exception — so, consistent with the
    content/ads/visuals executors (which also re-raise plain exceptions), the
    provider runs once. Re-execution comes only from crash re-delivery or the
    stale-job reclaim, both exercised separately."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_campaign_llm(monkeypatch, mode="transient")
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    await enqueue_tenant_job(
        pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}"
    )
    await _run_burst()
    assert llm["n"] == 1  # plain exception is NOT auto-retried by ARQ
    assert await _campaign_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED


@requires_stack
@pytest.mark.asyncio
async def test_crash_after_llm_before_commit_repeats_provider_persists_once(
    seeded, monkeypatch
):
    """DB effects effectively-once; ARQ at-least-once → a crash after the LLM call
    but before commit re-calls the provider (repeat external cost), yet persists
    exactly one plan and one usage event."""
    from aicmo.modules.campaigns import service as campaigns_service

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_campaign_llm(monkeypatch, duration_days=7)

    real_audit = campaigns_service.record_ai_generation
    state = {"crashed": False}

    async def _crash_once(*a, **k):
        if not state["crashed"]:
            state["crashed"] = True
            raise RuntimeError("crash-after-provider-before-commit")
        return await real_audit(*a, **k)

    monkeypatch.setattr(campaigns_service, "record_ai_generation", _crash_once)

    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    assert (await _exec_catch(ctx, jid))["status"] == "raised"
    assert await _campaign_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0

    assert (await _exec_catch(ctx, jid))["status"] == STATUS_COMPLETED
    assert await _campaign_count(ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1
    assert llm["n"] == 2  # LLM called TWICE for one persisted plan


# ---------------------------------------------------------------------
#  Idempotency, isolation, handler, stale recovery
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_idempotency_active_reuse_and_new_after_completed(seeded, monkeypatch):
    """An active idempotency key reuses the same job; after it completes, the same
    key is free to start a NEW job."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, duration_days=7)
    key = f"idem-{uuid.uuid4()}"

    jid1, reused1 = await _create_job(
        ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7), idem=key
    )
    assert reused1 is False
    jid2, reused2 = await _create_job(
        ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7), idem=key
    )
    assert reused2 is True and jid2 == jid1  # active → reused

    assert (await _exec(ctx, jid1))["status"] == STATUS_COMPLETED
    jid3, reused3 = await _create_job(
        ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7), idem=key
    )
    assert reused3 is False and jid3 != jid1  # completed → new job permitted


@requires_stack
@pytest.mark.asyncio
async def test_tenant_isolation_on_status_read(seeded, monkeypatch):
    """A job created by tenant 1 is a 404 for tenant 2 (IDOR-safe status read)."""
    ctx1 = _ctx(*seeded["t1"])
    ctx2 = _ctx(*seeded["t2"])
    await _seed_profile(ctx1)
    _stub_campaign_llm(monkeypatch, duration_days=7)
    jid, _ = await _create_job(ctx1, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await gen_service.get_job(s, tenant=ctx2, job_id=jid)
        assert exc.value.status_code == 404


@requires_stack
@pytest.mark.asyncio
async def test_handler_503_when_queue_unavailable(seeded):
    """The HTTP handler returns 503 (never a sync fallback, never an orphan job)
    when the ARQ pool is unavailable."""
    from aicmo.modules.campaigns.router import generate_campaign
    from aicmo.modules.campaigns.schemas import GenerateCampaignRequest

    class _Req:
        def __init__(self):
            self.headers: dict = {}

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    payload = GenerateCampaignRequest(
        campaign_type="product_launch",
        duration_days=7,
        platforms=["instagram"],
        goal="more sales",
    )
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await generate_campaign(
                payload=payload, request=_Req(), session=s, tenant=ctx, pool=None
            )
        assert exc.value.status_code == 503
    assert await _count("generation_jobs", ctx.brand_id) == 0  # no orphan job


@requires_stack
@pytest.mark.asyncio
async def test_stale_running_job_is_reclaimed(seeded, monkeypatch):
    """A campaign job abandoned RUNNING past the timeout is reclaimed by the
    existing atomic claim and completed (worker-death recovery)."""
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_campaign_llm(monkeypatch, duration_days=7)
    jid, _ = await _create_job(ctx, kind=CAMPAIGN_KIND, payload=_base_payload(7))
    stale = _utcnow_iso(gen_service.GENERATION_JOB_TIMEOUT_SECONDS + 60)
    await _set_status(jid, status="running", started_at=stale)
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    assert llm["n"] == 1
    assert await _campaign_count(ctx.brand_id) == 1


# ---------------------------------------------------------------------
#  Regression: the synchronous bundles caller still works
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_bundles_sync_caller_still_generates(seeded, monkeypatch):
    """The preserved synchronous `campaigns_service.generate` commits a plan on
    its own (the path bundles uses via asyncio.gather) and returns the full
    response — unchanged by the worker migration."""
    from aicmo.modules.campaigns import service as campaigns_service
    from aicmo.modules.campaigns.schemas import GenerateCampaignRequest

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, duration_days=7)
    req = GenerateCampaignRequest(
        campaign_type="product_launch",
        duration_days=7,
        platforms=["instagram"],
        goal="more sales",
    )
    async with SessionLocal() as s:
        resp = await campaigns_service.generate(s, tenant=ctx, payload=req)
    assert resp.duration_days == 7 and len(resp.calendar) == 7
    assert await _campaign_count(ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1


@requires_stack
@pytest.mark.asyncio
async def test_bundles_sync_caller_mismatch_still_502(seeded, monkeypatch):
    """The synchronous path keeps raising HTTP 502 on a day-count mismatch (the
    terminal worker classification does NOT leak into the sync caller)."""
    from aicmo.modules.campaigns import service as campaigns_service
    from aicmo.modules.campaigns.schemas import GenerateCampaignRequest

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_campaign_llm(monkeypatch, duration_days=7, mode="mismatch")
    req = GenerateCampaignRequest(
        campaign_type="product_launch",
        duration_days=7,
        platforms=["instagram"],
        goal="more sales",
    )
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await campaigns_service.generate(s, tenant=ctx, payload=req)
        assert exc.value.status_code == 502
    assert await _campaign_count(ctx.brand_id) == 0
