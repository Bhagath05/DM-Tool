"""P0-2B — ad generation moved to the ARQ worker, verified end-to-end.

REAL Postgres + REAL Redis + a REAL in-process arq worker (no mocked queue).
Skips when either backend is unreachable. Reuses the content pilot's fixtures
(seeded tenants, pool, burst worker, profile seed) and the generic job runner;
the provider calls (LLM text + image render) are the only things stubbed — no
paid calls. Billing (record_metered → usage_event) runs for real.

Covers Option A (best-effort image): the ad text + its charge always persist on
LLM success; the companion image is attached on success and skipped (with a
structured status) on quota exhaustion or provider failure; an LLM failure fails
the whole job. Plus the honest at-least-once provider-cost analysis.
"""

from __future__ import annotations

# The shared real-stack fixtures (seeded, pool) are imported from the content
# test module and reused as test parameters — the standard pytest fixture-reuse
# pattern, which ruff flags as F811 (parameter "redefines" the import).
# ruff: noqa: F811
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from aicmo.modules.generation.models import STATUS_COMPLETED, STATUS_FAILED, GenerationJob
from aicmo.queue.enqueue import enqueue_tenant_job

# Reuse the content pilot's real-stack fixtures + helpers (same generic infra).
from tests.generation.test_content_async_pg import (  # noqa: F401
    SessionLocal,
    _count,
    _create_job,
    _ctx,
    _exec,
    _exec_catch,
    _run_burst,
    _seed_profile,
    pool,
    requires_stack,
    seeded,
)

_AD_PAYLOAD = {
    "ad_type": "meta",
    "objective": "conversions",
    "goal": "more sales",
}


def _stub_ad_llm(monkeypatch, *, fail_first: int = 0):
    """Stub ONLY the ad LLM. Returns a call counter so a test can prove how many
    times the provider was actually invoked (the at-least-once cost)."""
    from aicmo.modules.ads import service as ads_service
    from aicmo.modules.ads.schemas import AdStrategy, AdTargeting

    strat = AdStrategy(
        trend_influence="none",
        audience_angle="SMB owners seeking growth",
        emotional_trigger="urgency",
        conversion_strategy="A clear CTA moves the viewer to buy now.",
    )
    targ = AdTargeting(
        audience_description="SMB owners in retail",
        interests=["retail", "marketing", "small business"],
        demographics=["25-45", "urban"],
        behaviors=["online shoppers", "frequent buyers"],
    )
    calls = {"n": 0}

    async def _fake(**kwargs):
        calls["n"] += 1
        if calls["n"] <= fail_first:
            raise RuntimeError("ad-llm-INTENTIONAL-failure")
        return strat, targ, {"headline": "Buy now", "primary_text": "Great deal"}, 10, 20

    monkeypatch.setattr(ads_service, "generate_ad", _fake)
    return calls


async def _fake_render_success(
    session,
    *,
    tenant,
    business_profile_id,
    platform,
    goal,
    tone,
    trend_report_id,
    landing_page_id,
    **kw,
):
    """Stand in for render_ad_image success: create REAL companion visual +
    render rows (so the ad's rendered_visual_id FK resolves) and return the
    response — no image provider call."""
    from aicmo.modules.visuals.models import GeneratedVisual
    from aicmo.modules.visuals.render_models import RenderedVisual
    from aicmo.modules.visuals.render_schemas import RenderedVisualResponse

    gv = GeneratedVisual(
        id=uuid.uuid4(),
        user_id=str(tenant.user_uuid),
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id,
        business_profile_id=business_profile_id,
        trend_report_id=trend_report_id,
        landing_page_id=landing_page_id,
        visual_type="ad_creative",
        platform=platform,
        goal=goal,
        tone=tone,
        strategy={},
        output={},
        is_saved=False,
    )
    session.add(gv)
    await session.flush()
    rv = RenderedVisual(
        id=uuid.uuid4(),
        user_id=str(tenant.user_uuid),
        organization_id=tenant.organization_id,
        brand_id=tenant.brand_id,
        visual_id=gv.id,
        provider="test",
        prompt="p",
        prompt_fingerprint="fp",
        file_path="/tmp/x.png",
        mime_type="image/png",
        width=100,
        height=100,
        cost_cents=0,
        latency_ms=0,
    )
    session.add(rv)
    await session.flush()
    return RenderedVisualResponse(
        id=rv.id,
        visual_id=gv.id,
        provider="test",
        width=100,
        height=100,
        mime_type="image/png",
        cost_cents=0,
        latency_ms=0,
        created_at=datetime.now(UTC),
        signed_url="https://x/img.png",
        slide_index=None,
    )


def _stub_image(monkeypatch, *, mode: str):
    from aicmo.modules.ads import service as ads_service

    async def _raise_429(*a, **kw):
        raise HTTPException(status_code=429, detail="daily render cap reached")

    async def _raise_provider(*a, **kw):
        raise RuntimeError("image-provider-INTENTIONAL-failure")

    async def _none(*a, **kw):
        return None

    fn = {
        "rendered": _fake_render_success,
        "quota": _raise_429,
        "provider": _raise_provider,
        "none": _none,
    }[mode]
    monkeypatch.setattr(ads_service, "render_ad_image", fn)


async def _ad_count(brand_id) -> int:
    return await _count("generated_ads", brand_id)


# ---------------------------------------------------------------------
#  Happy path + Option A best-effort image outcomes
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_ad_persists_with_image_on_success(seeded, pool, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_ad_llm(monkeypatch)
    _stub_image(monkeypatch, mode="rendered")
    jid, _ = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD)
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED, j.error_message
        assert j.result_summary["image_render"]["state"] == "rendered"
        row = (
            await s.execute(
                text("SELECT brand_id, rendered_visual_id FROM generated_ads WHERE id=:i"),
                {"i": j.result_content_id},
            )
        ).first()
        assert row is not None and row.brand_id == ctx.brand_id
        assert row.rendered_visual_id is not None  # image attached
    assert await _count("usage_event", ctx.brand_id) == 1


@requires_stack
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected"), [("quota", "quota_exhausted"), ("provider", "provider_failed")]
)
async def test_ad_best_effort_image_failure_still_persists_ad(
    seeded, pool, monkeypatch, mode, expected
):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_ad_llm(monkeypatch)
    _stub_image(monkeypatch, mode=mode)
    jid, _ = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD)
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED  # ad text succeeds even if image fails
        assert j.result_summary["image_render"]["state"] == expected
        row = (
            await s.execute(
                text("SELECT rendered_visual_id FROM generated_ads WHERE id=:i"),
                {"i": j.result_content_id},
            )
        ).first()
        assert row is not None and row.rendered_visual_id is None  # no image
    assert await _ad_count(ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1  # billing preserved


# ---------------------------------------------------------------------
#  LLM failure + billing correctness
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_ad_llm_failure_fails_job_no_ad_no_charge(seeded, pool, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_ad_llm(monkeypatch, fail_first=99)
    _stub_image(monkeypatch, mode="rendered")
    jid, _ = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD)
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    assert await _ad_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0


@requires_stack
@pytest.mark.asyncio
async def test_ad_retry_after_complete_no_duplicate(seeded, monkeypatch):
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_ad_llm(monkeypatch)
    _stub_image(monkeypatch, mode="none")
    jid, _ = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD)
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    again = await _exec(ctx, jid)  # redeliver the completed job
    assert again["status"] == "already_completed"
    assert await _ad_count(ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1


# ---------------------------------------------------------------------
#  HONEST at-least-once: crash after provider success, before DB commit
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_crash_after_llm_before_commit_repeats_provider_but_persists_once(
    seeded, monkeypatch
):
    """ARQ is at-least-once. If the worker dies AFTER the LLM call succeeds but
    BEFORE the DB commit, nothing persists and the retry RE-CALLS the provider
    (repeat external cost). DB effects remain exactly-once (one ad, one charge).
    This proves DB idempotency != exactly-once provider execution."""
    from aicmo.modules.ads import service as ads_service

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_ad_llm(monkeypatch)  # counts provider calls
    _stub_image(monkeypatch, mode="none")

    # Crash AFTER the LLM call (which already incurred cost) but before commit,
    # on the first attempt only, by failing a post-LLM persistence step.
    real_audit = ads_service.record_ai_generation
    state = {"crashed": False}

    async def _crash_once(*a, **k):
        if not state["crashed"]:
            state["crashed"] = True
            raise RuntimeError("worker-crash-after-provider-before-commit")
        return await real_audit(*a, **k)

    monkeypatch.setattr(ads_service, "record_ai_generation", _crash_once)

    jid, _ = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD)
    r1 = await _exec_catch(ctx, jid)  # attempt 1: LLM ok, then crash → rollback
    assert r1["status"] == "raised"
    assert await _ad_count(ctx.brand_id) == 0  # nothing persisted
    assert await _count("usage_event", ctx.brand_id) == 0

    r2 = await _exec_catch(ctx, jid)  # retry: reclaims the failed job → succeeds
    assert r2["status"] == STATUS_COMPLETED
    assert await _ad_count(ctx.brand_id) == 1  # exactly one ad
    assert await _count("usage_event", ctx.brand_id) == 1  # exactly one charge
    assert llm["n"] == 2  # BUT the LLM provider was called TWICE (at-least-once cost)


# ---------------------------------------------------------------------
#  Idempotency lifecycle + handler 503
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_ad_idempotency_active_reuse_and_new_after_completed(seeded):
    ctx = _ctx(*seeded["t1"])
    key = f"ad-{uuid.uuid4().hex}"
    j1, r1 = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD, idem=key)
    _j2, r2 = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD, idem=key)
    assert r1 is False and r2 is True  # active → reuse
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE generation_jobs SET status='completed' WHERE id=:i"), {"i": j1}
        )
        await s.commit()
    j3, r3 = await _create_job(ctx, kind="ad", payload=_AD_PAYLOAD, idem=key)
    assert r3 is False and j3 != j1  # completed → a resubmit is a NEW generation


@requires_stack
@pytest.mark.asyncio
async def test_ad_handler_503_when_redis_down(seeded):
    from aicmo.modules.ads.router import generate_ad
    from aicmo.modules.ads.schemas import GenerateAdRequest

    class _Req:
        def __init__(self):
            self.headers: dict = {}

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    payload = GenerateAdRequest(ad_type="meta", objective="conversions", goal="more sales")
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await generate_ad(payload=payload, request=_Req(), session=s, tenant=ctx, pool=None)
        assert exc.value.status_code == 503
