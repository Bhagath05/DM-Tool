"""P0-2C — visual generation moved to the ARQ worker, verified end-to-end.

REAL Postgres + REAL Redis + a REAL in-process arq worker (no mocked queue).
Skips when either backend is unreachable. Reuses the content/ads fixtures. Only
the external providers are stubbed — the LLM (`generate_visual`) and the image
seam (`_render_single_png`); the REAL `_render_visual_rows` runs, so the daily-cap
preflight, the N-slide render loop and all-or-nothing rollback are exercised
against the real DB. Billing (`record_metered` → usage_event) is real.

Image policy is STRICT for image types: a render failure fails the whole job and
leaves no partial visual / render / usage_event. `reel` is brief-only.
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

from aicmo.config import get_settings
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
    pool,
    requires_stack,
    seeded,
)

_RENDER_CALLS = {"n": 0}


def _base_payload(visual_type: str = "ad_creative") -> dict:
    return {"visual_type": visual_type, "platform": "instagram", "goal": "more sales"}


def _set_cap(monkeypatch, n: int) -> None:
    monkeypatch.setenv("IMAGE_RENDER_DAILY_CAP", str(n))
    get_settings.cache_clear()


def _stub_visual_llm(monkeypatch, *, visual_type="ad_creative", slide_count=1, fail_first=0):
    from aicmo.modules.visuals import service as visuals_service
    from aicmo.modules.visuals.schemas import VisualStrategy

    strat = VisualStrategy(
        visual_concept="minimalist product hero",
        emotional_trigger="urgency",
        audience_angle="SMB owners seeking growth",
        trend_influence="none",
        composition_principle="rule of thirds",
        conversion_rationale="a clear CTA drives the click",
    )
    output: dict = {"headline": "Buy now"}
    if visual_type == "carousel":
        output = {"slide_designs": [{"n": i} for i in range(slide_count)]}
    calls = {"n": 0}

    async def _fake(**kwargs):
        calls["n"] += 1
        if calls["n"] <= fail_first:
            raise RuntimeError("visual-llm-INTENTIONAL-failure")
        return strat, output, 10, 20

    monkeypatch.setattr(visuals_service, "generate_visual", _fake)
    return calls


def _stub_render_png(monkeypatch, *, fail_on_slide=None, fail_all=False):
    """Stub the image seam. Real _render_visual_rows (cap preflight + loop) still
    runs; this just creates a RenderedVisual row instead of calling a provider /
    writing a PNG. Counts calls so a test can prove the preflight ran BEFORE any
    provider call."""
    from aicmo.modules.visuals import render as render_mod
    from aicmo.modules.visuals.render_models import RenderedVisual

    _RENDER_CALLS["n"] = 0

    async def _fake(session, *, tenant, visual_id, visual, profile, brief, quality, recent_concept_families, slide_index):
        _RENDER_CALLS["n"] += 1
        if fail_all or (fail_on_slide is not None and slide_index == fail_on_slide):
            raise RuntimeError("image-provider-INTENTIONAL-failure")
        rv = RenderedVisual(
            id=uuid.uuid4(), user_id=str(tenant.user_uuid),
            organization_id=tenant.organization_id, brand_id=tenant.brand_id,
            visual_id=visual_id, provider="test", prompt="p",
            prompt_fingerprint=uuid.uuid4().hex, file_path=f"/tmp/{uuid.uuid4()}.png",
            mime_type="image/png", width=100, height=100, cost_cents=0, latency_ms=0,
            slide_index=slide_index,
        )
        session.add(rv)
        await session.flush()
        return rv

    monkeypatch.setattr(render_mod, "_render_single_png", _fake)


async def _visual_count(brand_id) -> int:
    return await _count("generated_visuals", brand_id)


async def _render_count(brand_id) -> int:
    return await _count("rendered_visuals", brand_id)


# ---------------------------------------------------------------------
#  Happy paths: image type + reel
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_visual_persists_with_render(seeded, pool, monkeypatch):
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="ad_creative")
    _stub_render_png(monkeypatch)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("ad_creative"))
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED, j.error_message
        assert j.result_summary["render"]["state"] == "rendered"
        row = (await s.execute(
            text("SELECT brand_id FROM generated_visuals WHERE id=:i"), {"i": j.result_content_id}
        )).first()
        assert row is not None and row.brand_id == ctx.brand_id
    assert await _render_count(ctx.brand_id) == 1  # single-image cap consumption
    assert await _count("usage_event", ctx.brand_id) == 1  # exactly one


@requires_stack
@pytest.mark.asyncio
async def test_reel_is_brief_only_no_render_no_provider(seeded, pool, monkeypatch):
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="reel")
    _stub_render_png(monkeypatch)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("reel"))
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_COMPLETED
        assert j.result_summary["render"]["state"] == "brief_only"
    assert _RENDER_CALLS["n"] == 0  # image provider NOT invoked for reel
    assert await _render_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 1


# ---------------------------------------------------------------------
#  Carousel: N-slide consumption, preflight, all-or-nothing
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_carousel_consumes_n_slide_cap(seeded, pool, monkeypatch):
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="carousel", slide_count=3)
    _stub_render_png(monkeypatch)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("carousel"))
    await enqueue_tenant_job(pool, "run_generation_job", str(jid), tenant=ctx, _job_id=f"gen:{jid}")
    await _run_burst()
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_COMPLETED
    assert await _render_count(ctx.brand_id) == 3  # one render per slide
    assert await _count("usage_event", ctx.brand_id) == 1  # still ONE usage event


@requires_stack
@pytest.mark.asyncio
async def test_carousel_insufficient_cap_preflight_before_provider(seeded, monkeypatch):
    """Cap < slide_count → the preflight 429s BEFORE any provider call; the job
    fails with no partial render and no usage event."""
    _set_cap(monkeypatch, 2)  # cap 2 < 3 slides
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="carousel", slide_count=3)
    _stub_render_png(monkeypatch)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("carousel"))
    r = await _exec_catch(ctx, jid)
    assert r["status"] == "raised"
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "VisualImageQuotaExhaustedError"
    assert _RENDER_CALLS["n"] == 0  # preflight blocked BEFORE any provider call
    assert await _render_count(ctx.brand_id) == 0  # no partial renders / cap burn
    assert await _visual_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0


@requires_stack
@pytest.mark.asyncio
async def test_carousel_all_or_nothing_on_mid_slide_failure(seeded, monkeypatch):
    """A failure on the 3rd slide rolls back the first two renders + the visual +
    the usage event — all-or-nothing."""
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="carousel", slide_count=3)
    _stub_render_png(monkeypatch, fail_on_slide=2)  # slides 0,1 ok; 2 fails
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("carousel"))
    r = await _exec_catch(ctx, jid)
    assert r["status"] == "raised"
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    assert await _render_count(ctx.brand_id) == 0  # no partial slides persisted
    assert await _visual_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0


# ---------------------------------------------------------------------
#  Strict provider failure + billing correctness
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_strict_image_provider_failure_fails_job(seeded, monkeypatch):
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="ad_creative")
    _stub_render_png(monkeypatch, fail_all=True)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("ad_creative"))
    r = await _exec_catch(ctx, jid)
    assert r["status"] == "raised"
    async with SessionLocal() as s:
        j = await s.get(GenerationJob, jid)
        assert j.status == STATUS_FAILED
        assert j.error_category == "VisualImageProviderFailedError"
    assert await _visual_count(ctx.brand_id) == 0  # no partial visual
    assert await _render_count(ctx.brand_id) == 0
    assert await _count("usage_event", ctx.brand_id) == 0  # zero on failure


@requires_stack
@pytest.mark.asyncio
async def test_visual_llm_failure_fails_job_no_charge(seeded, monkeypatch):
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, fail_first=99)
    _stub_render_png(monkeypatch)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("ad_creative"))
    r = await _exec_catch(ctx, jid)
    assert r["status"] == "raised"
    async with SessionLocal() as s:
        assert (await s.get(GenerationJob, jid)).status == STATUS_FAILED
    assert await _visual_count(ctx.brand_id) == 0
    assert _RENDER_CALLS["n"] == 0  # never reached the renderer
    assert await _count("usage_event", ctx.brand_id) == 0


@requires_stack
@pytest.mark.asyncio
async def test_retry_after_complete_no_duplicate(seeded, monkeypatch):
    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    _stub_visual_llm(monkeypatch, visual_type="ad_creative")
    _stub_render_png(monkeypatch)
    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("ad_creative"))
    assert (await _exec(ctx, jid))["status"] == STATUS_COMPLETED
    again = await _exec(ctx, jid)  # redeliver the completed job
    assert again["status"] == "already_completed"
    assert await _visual_count(ctx.brand_id) == 1
    assert await _render_count(ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1


# ---------------------------------------------------------------------
#  Crash-after-provider (honest at-least-once), idempotency, 503
# ---------------------------------------------------------------------


@requires_stack
@pytest.mark.asyncio
async def test_crash_after_llm_before_commit_repeats_provider_persists_once(seeded, monkeypatch):
    """DB effects exactly-once; ARQ at-least-once → a crash after the LLM call
    but before commit re-calls the provider (repeat external cost)."""
    from aicmo.modules.visuals import service as visuals_service

    _set_cap(monkeypatch, 10)
    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    llm = _stub_visual_llm(monkeypatch, visual_type="ad_creative")
    _stub_render_png(monkeypatch)

    real_audit = visuals_service.record_ai_generation
    state = {"crashed": False}

    async def _crash_once(*a, **k):
        if not state["crashed"]:
            state["crashed"] = True
            raise RuntimeError("crash-after-provider-before-commit")
        return await real_audit(*a, **k)

    monkeypatch.setattr(visuals_service, "record_ai_generation", _crash_once)

    jid, _ = await _create_job(ctx, kind="visual", payload=_base_payload("ad_creative"))
    assert (await _exec_catch(ctx, jid))["status"] == "raised"
    assert await _visual_count(ctx.brand_id) == 0  # nothing persisted
    assert await _count("usage_event", ctx.brand_id) == 0

    assert (await _exec_catch(ctx, jid))["status"] == STATUS_COMPLETED
    assert await _visual_count(ctx.brand_id) == 1
    assert await _count("usage_event", ctx.brand_id) == 1
    assert llm["n"] == 2  # LLM provider called TWICE for one persisted visual


@requires_stack
@pytest.mark.asyncio
async def test_visual_idempotency_active_reuse_and_new_after_completed(seeded):
    ctx = _ctx(*seeded["t1"])
    key = f"v-{uuid.uuid4().hex}"
    j1, r1 = await _create_job(ctx, kind="visual", payload=_base_payload(), idem=key)
    _j2, r2 = await _create_job(ctx, kind="visual", payload=_base_payload(), idem=key)
    assert r1 is False and r2 is True
    async with SessionLocal() as s:
        await s.execute(text("UPDATE generation_jobs SET status='completed' WHERE id=:i"), {"i": j1})
        await s.commit()
    j3, r3 = await _create_job(ctx, kind="visual", payload=_base_payload(), idem=key)
    assert r3 is False and j3 != j1


@requires_stack
@pytest.mark.asyncio
async def test_visual_tenant_isolation_on_status_read(seeded):
    from aicmo.modules.generation import service as gen_service

    ctx1 = _ctx(*seeded["t1"])
    ctx2 = _ctx(*seeded["t2"])
    jid, _ = await _create_job(ctx1, kind="visual", payload=_base_payload())
    async with SessionLocal() as s:
        assert (await gen_service.get_job(s, tenant=ctx1, job_id=jid)).id == jid
        with pytest.raises(HTTPException) as exc:
            await gen_service.get_job(s, tenant=ctx2, job_id=jid)
        assert exc.value.status_code == 404


@requires_stack
@pytest.mark.asyncio
async def test_visual_handler_503_when_redis_down(seeded):
    from aicmo.modules.visuals.router import generate_visual
    from aicmo.modules.visuals.schemas import GenerateVisualRequest

    class _Req:
        def __init__(self):
            self.headers: dict = {}

    ctx = _ctx(*seeded["t1"])
    await _seed_profile(ctx)
    payload = GenerateVisualRequest(visual_type="ad_creative", platform="instagram", goal="more sales")
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as exc:
            await generate_visual(payload=payload, request=_Req(), session=s, tenant=ctx, pool=None)
        assert exc.value.status_code == 503
