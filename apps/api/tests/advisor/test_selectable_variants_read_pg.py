"""P0-5E.4A — selectable-variants read contract (disposable PG).

The authoritative recommendation read now exposes ``selectable_variants`` derived
from the recommendation's OWN asset ``output`` (the same allowlist the selection
endpoint validates against). These tests pin: the full set is returned, recommended
and selected variants are identified, previews match the authoritative asset, the
set is tenant/brand-scoped, the dedicated GET and the embedded snapshot agree, and
the read performs NO writes and invokes NO builder/provider.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.advisor import creative_recommendation_read as rd
from aicmo.modules.advisor import creative_recommendation_select as sel
from aicmo.modules.generation import service as gen_service
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")

_DEFAULT_OUTPUT = {
    "cta_variants": ["Buy now", "Shop today", "Grab yours"],
    "hashtags": ["#x"],  # not a variant field — must be ignored
}


def _ctx(org, brand, user) -> TenantContext:
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=brand,
        member_id=user, role_slugs=frozenset(), permissions=frozenset(),
    )


async def _seed(s, tag, *, output=None, job_status="completed"):
    output = _DEFAULT_OUTPUT if output is None else output
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    prof, content, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rec, cr = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                    {"i": user, "c": f"sv{tag}", "e": f"{tag}@sv.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"svo{tag}", "n": "O", "o": user})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                         "VALUES (:i,:o,:s,:n,:u)"), {"i": brand, "o": org, "s": f"svb{tag}", "n": "B", "u": user})
    await s.execute(
        text("INSERT INTO business_profiles (id, organization_id, brand_id, user_id, business_name, "
             " industry, target_audience, brand_tone) "
             "VALUES (:i,:o,:b,:u,'Biz','retail','local shoppers','friendly')"),
        {"i": prof, "o": org, "b": brand, "u": str(user)},
    )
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
             "VALUES (:i,:o,:b,:u,'content',:st,'{}'::jsonb,:rid,:ts,:ts)"),
        {"i": job, "o": org, "b": brand, "u": user, "rid": content, "ts": now, "st": job_status},
    )
    await s.execute(
        text("INSERT INTO advisor_recommendations (id, organization_id, brand_id, user_id, record_type, "
             " title, description, why, status, impact_score, confidence, source_surface, source_fingerprint, "
             " expected_result, impact_category, created_at, updated_at) "
             "VALUES (:i,:o,:b,:u,'recommendation_created','Publish this','desc','why text','not_started',0,70,"
             " 'creative_generation',:fp,'May lift engagement','lead',:ts,:ts)"),
        {"i": rec, "o": org, "b": brand, "u": str(user), "fp": f"sv:{job}:content:{content}:v1", "ts": now},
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


async def _read(ctx, job_id):
    async with SessionLocal() as s:
        job = await gen_service.get_job(s, tenant=ctx, job_id=job_id)
        resp = await rd.read_for_job(s, tenant=ctx, job=job)
        await s.commit()
        return resp


# ---------------------------------------------------------------------
#  (1) Full set returned, (2) recommended identified, (4) content matches.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_read_returns_full_selectable_set_with_matching_content():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    resp = await _read(_ctx(d.org, d.brand, d.user), d.job)
    rec = resp.recommendation
    assert resp.available and rec is not None
    sv = {v.variant_key: v.preview for v in rec.selectable_variants}
    # Full allowlisted set — the 3 cta_variants, nothing invented, hashtags ignored.
    assert set(sv) == {"output.cta_variants.0", "output.cta_variants.1", "output.cta_variants.2"}
    # (4) previews are the authoritative asset content.
    assert sv["output.cta_variants.0"] == "Buy now"
    assert sv["output.cta_variants.1"] == "Shop today"
    assert sv["output.cta_variants.2"] == "Grab yours"
    # (2) recommended variant is identified AND is a member of the selectable set.
    assert rec.recommended_variant and rec.recommended_variant.variant_key == "output.cta_variants.0"
    assert rec.recommended_variant.variant_key in sv
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (3) Selected variant identified + stays a member of the set.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_selected_variant_identified_in_set():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    ctx = _ctx(d.org, d.brand, d.user)
    async with SessionLocal() as s:
        job = await gen_service.get_job(s, tenant=ctx, job_id=d.job)
        await sel.select_variant(s, tenant=ctx, job=job, variant_key="output.cta_variants.2")
        await s.commit()
    resp = await _read(ctx, d.job)
    rec = resp.recommendation
    assert rec and rec.selected_variant and rec.selected_variant.variant_key == "output.cta_variants.2"
    keys = {v.variant_key for v in rec.selectable_variants}
    assert rec.selected_variant.variant_key in keys
    # recommended is preserved + distinct from the user selection.
    assert rec.recommended_variant is not None
    assert rec.recommended_variant.variant_key == "output.cta_variants.0"
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (5) Missing asset → empty set, read still available (not a failure).
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_missing_asset_yields_empty_set_but_available():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        # Remove the asset row AFTER the recommendation exists.
        await s.execute(text("DELETE FROM generated_content WHERE id=:i"), {"i": d.content})
        await s.commit()
    resp = await _read(_ctx(d.org, d.brand, d.user), d.job)
    assert resp.available and resp.recommendation is not None
    assert resp.recommendation.selectable_variants == []
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (6) Cross-BRAND asset is not loaded (brand-scoped) → empty set.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_asset_under_a_different_brand_is_not_loaded():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        # Move the asset to a second brand in the SAME org. The recommendation
        # still references it, but _load_output is scoped to the recommendation's
        # brand, so the output must NOT be read cross-brand.
        other_brand = uuid.uuid4()
        await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                             "VALUES (:i,:o,:s,:n,:u)"),
                        {"i": other_brand, "o": d.org, "s": f"svb2{uuid.uuid4().hex[:6]}", "n": "B2", "u": d.user})
        await s.execute(text("UPDATE generated_content SET brand_id=:ob WHERE id=:i"),
                        {"ob": other_brand, "i": d.content})
        await s.commit()
    resp = await _read(_ctx(d.org, d.brand, d.user), d.job)
    assert resp.available and resp.recommendation is not None
    assert resp.recommendation.selectable_variants == []  # brand filter prevented the read
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (7) Cross-TENANT read returns nothing (org+brand scoped).
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_read_sees_no_recommendation():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    foreign = _ctx(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    async with SessionLocal() as s:
        # A foreign tenant cannot even resolve the job (404 upstream); the read
        # layer independently filters by org+brand and returns no recommendation.
        job = SimpleNamespace(id=d.job, status="completed")
        view = await rd._load_view(s, tenant=foreign, job=job)  # type: ignore[arg-type]
        await s.commit()
    assert view is None
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (9) Empty variant set when the asset has no variant fields.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_asset_without_variant_fields_yields_empty_set():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], output={"body": "copy only", "hashtags": ["#x"]})
        await s.commit()
    resp = await _read(_ctx(d.org, d.brand, d.user), d.job)
    assert resp.available and resp.recommendation is not None
    assert resp.recommendation.selectable_variants == []
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (8) + (11) Backward-compatible: existing fields unchanged; field additive.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_existing_fields_unchanged_and_field_is_additive():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    resp = await _read(_ctx(d.org, d.brand, d.user), d.job)
    rec = resp.recommendation
    assert rec is not None
    # All pre-P0-5E.4A fields still present + sourced from the authoritative records.
    assert rec.verdict == "OK"
    assert rec.recommendation == "Publish this"
    assert rec.reason == "why text"
    assert rec.confidence == 70
    assert rec.expected_result == "May lift engagement"
    assert rec.business_impact_category == "lead"
    assert rec.recommended_variant is not None
    assert rec.selected_variant is None
    assert rec.alternatives == []          # untouched / still deferred
    assert rec.approval_reference is None   # untouched / still deferred
    assert rec.status == "ready" and rec.version == 1
    # The new field is purely additive.
    assert isinstance(rec.selectable_variants, list) and len(rec.selectable_variants) == 3
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (12) Dedicated GET and embedded snapshot are consistent.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_dedicated_and_embedded_snapshot_agree():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    ctx = _ctx(d.org, d.brand, d.user)
    async with SessionLocal() as s:
        job = await gen_service.get_job(s, tenant=ctx, job_id=d.job)
        dedicated = await rd.read_for_job(s, tenant=ctx, job=job)
        snapshot = await rd.snapshot_for_job(s, tenant=ctx, job=job)
        await s.commit()
    assert dedicated.recommendation is not None and snapshot is not None
    dedi = [(v.variant_key, v.preview, v.label) for v in dedicated.recommendation.selectable_variants]
    snap = [(v.variant_key, v.preview, v.label) for v in snapshot.selectable_variants]
    assert dedi == snap and len(dedi) == 3
    await _cleanup(d)


# ---------------------------------------------------------------------
#  (13) + (14) GET performs NO writes and invokes NO builder/provider.
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_read_performs_no_writes_and_no_builder_or_provider():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()

    async def _counts():
        async with SessionLocal() as s:
            cr = (await s.execute(text("SELECT count(*) FROM creative_recommendation WHERE brand_id=:b"),
                                  {"b": d.brand})).scalar_one()
            ar = (await s.execute(text("SELECT count(*) FROM advisor_recommendations WHERE brand_id=:b"),
                                  {"b": d.brand})).scalar_one()
            ae = (await s.execute(text("SELECT count(*) FROM audit_events WHERE brand_id=:b"),
                                  {"b": d.brand})).scalar_one()
            pops = (await s.execute(text("SELECT count(*) FROM provider_operations WHERE generation_job_id=:j"),
                                    {"j": d.job})).scalar_one()
            sel_key = (await s.execute(text("SELECT selected_variant_key FROM creative_recommendation WHERE id=:i"),
                                       {"i": d.cr})).scalar_one()
        return (cr, ar, ae, pops, sel_key)

    before = await _counts()
    ctx = _ctx(d.org, d.brand, d.user)
    # Several reads — a pure read path must never mutate.
    await _read(ctx, d.job)
    await _read(ctx, d.job)
    after = await _counts()
    assert before == after
    # No builder/provider was even in play (no new rows, no provider op).
    assert after[3] == 0  # provider_operations
    # Structural guarantee: the read module does not reference the builder.
    assert not hasattr(rd, "CreativeRecommendationBuilder")
    await _cleanup(d)
