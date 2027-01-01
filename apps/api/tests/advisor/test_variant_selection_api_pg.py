"""P0-5E.2 — variant selection write path (disposable PG).

Covers server-enumerated variant validation, tenant/ownership safety, actor +
timestamp persistence, AI-recommendation immutability, idempotency, concurrency,
and that NO approval/execution/quota/provider state is created.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.advisor import creative_recommendation_select as sel
from aicmo.modules.advisor.creative_recommendation_schemas import SelectVariantRequest
from aicmo.modules.generation import router as gen_router
from aicmo.modules.generation import service as gen_service
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")

_DEFAULT_OUTPUT = {"cta_variants": ["Buy now", "Shop today", "Grab yours"], "hashtags": ["#x"]}


def _ctx(org, brand, user) -> TenantContext:
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=brand,
        member_id=user, role_slugs=frozenset(), permissions=frozenset(),
    )


def _req() -> Request:
    return cast(Request, SimpleNamespace(state=SimpleNamespace(request_id="req-1")))


async def _seed(s, tag, *, output=None, with_rec=True):
    output = _DEFAULT_OUTPUT if output is None else output
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    prof, content, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rec, cr = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                    {"i": user, "c": f"sel{tag}", "e": f"{tag}@sel.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"so{tag}", "n": "O", "o": user})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                         "VALUES (:i,:o,:s,:n,:u)"), {"i": brand, "o": org, "s": f"sb{tag}", "n": "B", "u": user})
    await s.execute(
        text("INSERT INTO business_profiles (id, organization_id, brand_id, user_id, business_name, "
             " industry, target_audience, brand_tone) "
             "VALUES (:i,:o,:b,:u,'Biz','retail','local shoppers','friendly')"),
        {"i": prof, "o": org, "b": brand, "u": str(user)},
    )
    import json
    await s.execute(
        text("INSERT INTO generated_content (id, organization_id, brand_id, user_id, business_profile_id, "
             " content_type, platform, goal, tone, strategy, output) "
             "VALUES (:i,:o2,:b,:u,:p,'social_post','instagram','leads','friendly','{}'::jsonb, "
             " CAST(:o AS jsonb))"),
        {"i": content, "o2": org, "b": brand, "u": str(user), "p": prof, "o": json.dumps(output)},
    )
    await s.execute(
        text("INSERT INTO generation_jobs (id, organization_id, brand_id, created_by_user_id, kind, status, "
             " request_payload, result_content_id, started_at, finished_at) "
             "VALUES (:i,:o,:b,:u,'content','completed','{}'::jsonb,:rid,:ts,:ts)"),
        {"i": job, "o": org, "b": brand, "u": user, "rid": content, "ts": now},
    )
    if with_rec:
        await s.execute(
            text("INSERT INTO advisor_recommendations (id, organization_id, brand_id, user_id, record_type, "
                 " title, description, status, impact_score, confidence, source_surface, source_fingerprint, "
                 " created_at, updated_at) "
                 "VALUES (:i,:o,:b,:u,'recommendation_created','T','', 'not_started',0,70,'creative_generation',"
                 " :fp,:ts,:ts)"),
            {"i": rec, "o": org, "b": brand, "u": str(user), "fp": f"creative:{job}:content:{content}:v1", "ts": now},
        )
        await s.execute(
            text("INSERT INTO creative_recommendation (id, organization_id, brand_id, advisor_recommendation_id, "
                 " generation_job_id, result_kind, result_id, recommended_variant_key, status, schema_version) "
                 "VALUES (:i,:o,:b,:r,:j,'content',:rid,'output.cta_variants.0','ready',1)"),
            {"i": cr, "o": org, "b": brand, "r": rec, "j": job, "rid": content},
        )
    return SimpleNamespace(org=org, brand=brand, user=user, job=job, content=content, rec=rec, cr=cr)


async def _cleanup(d):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": d.org})
        await s.execute(text("DELETE FROM users WHERE id=:u"), {"u": d.user})
        await s.commit()


async def _row(s, cr):
    return (await s.execute(
        text("SELECT selected_variant_key, selected_by_user_id, selected_at, recommended_variant_key, updated_at "
             "FROM creative_recommendation WHERE id=:i"), {"i": cr})).first()


async def _get_job(s, ctx, job_id):
    return await gen_service.get_job(s, tenant=ctx, job_id=job_id)


# ---------------------------------------------------------------------
#  Successful selection.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_valid_selection_persists_actor_and_timestamp():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        view = await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.cta_variants.1")
        await s.commit()
    assert view.selected_variant and view.selected_variant.variant_key == "output.cta_variants.1"
    # AI recommendation untouched.
    assert view.recommended_variant and view.recommended_variant.variant_key == "output.cta_variants.0"
    async with SessionLocal() as s:
        r = await _row(s, d.cr)
    assert r.selected_variant_key == "output.cta_variants.1"
    assert str(r.selected_by_user_id) == str(d.user)
    assert r.selected_at is not None
    assert r.recommended_variant_key == "output.cta_variants.0"  # never overwritten
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_primary_scalar_is_selectable():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], output={"primary": "The strongest line", "variants": ["a", "b"]})
        await s.commit()
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        view = await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.primary")
        await s.commit()
    assert view.selected_variant and view.selected_variant.variant_key == "output.primary"
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Variant validation (server enumeration is the boundary).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_key", [
    "output.cta_variants.9",          # out-of-range index
    "output.subject_lines.0",         # field not present in THIS asset
    "output.hashtags.0",              # not an allowlisted variant field
    "output.__proto__",               # arbitrary path
    "../../etc/passwd",               # malformed path
    "primary",                        # missing output. prefix
    "output.cta_variants",            # list field without an index
    "",                               # handled by schema; here the service still rejects
])
async def test_invalid_keys_rejected(bad_key):
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        with pytest.raises(HTTPException) as ei:
            await sel.select_variant(s, tenant=ctx, job=job, variant_key=bad_key)
        assert ei.value.status_code == 422
    async with SessionLocal() as s:
        r = await _row(s, d.cr)
    assert r.selected_variant_key is None  # nothing persisted on rejection
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_empty_output_fails_safe():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], output={"body": "no variants here"})
        await s.commit()
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        with pytest.raises(HTTPException) as ei:
            await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.cta_variants.0")
        assert ei.value.status_code == 422
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Tenant & ownership.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_job_is_404():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    foreign = _ctx(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as ei:
            await gen_router.select_generation_variant(
                job_id=d.job, payload=SelectVariantRequest(variant_key="output.cta_variants.0"),
                request=_req(), session=s, tenant=foreign)
        assert ei.value.status_code == 404
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_client_cannot_steer_via_body_only_variant_key_accepted():
    # The request model accepts ONLY variant_key; extra fields are ignored.
    req = SelectVariantRequest.model_validate(
        {"variant_key": "output.cta_variants.0", "organization_id": str(uuid.uuid4()),
         "brand_id": str(uuid.uuid4()), "result_id": str(uuid.uuid4())})
    assert req.variant_key == "output.cta_variants.0"
    assert not hasattr(req, "organization_id")


# ---------------------------------------------------------------------
#  Idempotency & concurrency.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_idempotent_reselection_does_not_churn():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.cta_variants.1")
        await s.commit()
    async with SessionLocal() as s:
        first = await _row(s, d.cr)
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.cta_variants.1")  # same
        await s.commit()
    async with SessionLocal() as s:
        second = await _row(s, d.cr)
    assert second.selected_at == first.selected_at  # no timestamp churn on identical re-select
    # No duplicate audit row for the no-op re-selection.
    async with SessionLocal() as s:
        n = (await s.execute(
            text("SELECT count(*) FROM audit_events WHERE action='creative_recommendation.variant_selected' "
                 "AND target_id=:t"), {"t": d.cr})).scalar_one()
    assert n == 1
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_selection_is_consistent():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()

    async def _pick(key):
        async with SessionLocal() as s:
            ctx = _ctx(d.org, d.brand, d.user)
            job = await _get_job(s, ctx, d.job)
            await sel.select_variant(s, tenant=ctx, job=job, variant_key=key)
            await s.commit()

    await asyncio.gather(_pick("output.cta_variants.0"), _pick("output.cta_variants.2"))
    async with SessionLocal() as s:
        r = await _row(s, d.cr)
    # A single consistent winner — not a mix; actor + timestamp set.
    assert r.selected_variant_key in ("output.cta_variants.0", "output.cta_variants.2")
    assert r.selected_by_user_id is not None and r.selected_at is not None
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Regression: no approval / execution / quota / provider side effects.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_selection_creates_no_approval_or_execution_state():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        ctx = _ctx(d.org, d.brand, d.user)
        job = await _get_job(s, ctx, d.job)
        await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.cta_variants.0")
        await s.commit()
    async with SessionLocal() as s:
        approvals = (await s.execute(
            text("SELECT count(*) FROM agent_action_approvals WHERE brand_id=:b"), {"b": d.brand})).scalar_one()
        quota = (await s.execute(
            text("SELECT count(*) FROM quota_reservation WHERE generation_job_id=:j"), {"j": d.job})).scalar_one()
        pops = (await s.execute(
            text("SELECT count(*) FROM provider_operations WHERE generation_job_id=:j"), {"j": d.job})).scalar_one()
    assert approvals == 0 and quota == 0 and pops == 0
    await _cleanup(d)
