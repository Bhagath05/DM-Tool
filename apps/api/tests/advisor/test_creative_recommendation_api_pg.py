"""P0-5C.3 — Creative Recommendation read API (disposable PG).

Exercises the dedicated endpoint function + the embedded snapshot + the read
service: availability states, tenant isolation (404), authoritative-only fields
(no fabrication), recommended vs selected separation, and read-only guarantees
(no build, no writes, no quota/provider-op, no status change).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.generation import router as gen_router
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


@dataclass
class Seed:
    org: uuid.UUID
    brand: uuid.UUID
    user: uuid.UUID
    job: uuid.UUID
    rid: uuid.UUID
    rec: uuid.UUID
    cr: uuid.UUID


def _ctx(org, brand, user) -> TenantContext:
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=brand,
        member_id=user, role_slugs=frozenset(), permissions=frozenset(),
    )


async def _seed(s, tag, *, status="completed", with_rec=True, selected=False) -> Seed:
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job, rid, rec, cr = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                    {"i": user, "c": f"api{tag}", "e": f"{tag}@api.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"ao{tag}", "n": "O", "o": user})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                         "VALUES (:i,:o,:s,:n,:u)"), {"i": brand, "o": org, "s": f"ab{tag}", "n": "B", "u": user})
    await s.execute(
        text("INSERT INTO generation_jobs (id, organization_id, brand_id, created_by_user_id, kind, "
             " status, request_payload, result_content_id, started_at, finished_at) "
             "VALUES (:i,:o,:b,:u,'content',:st,'{}'::jsonb,:rid,:ts,:ts)"),
        {"i": job, "o": org, "b": brand, "u": user, "st": status, "rid": rid, "ts": now},
    )
    if with_rec:
        await s.execute(
            text("INSERT INTO advisor_recommendations "
                 "(id, organization_id, brand_id, user_id, record_type, title, description, status, "
                 " impact_score, confidence, impact_category, why, data_used, expected_result, "
                 " source_surface, source_fingerprint, created_at, updated_at) "
                 "VALUES (:i,:o,:b,:u,'recommendation_created','Recommendation for your generated content','', "
                 " 'not_started',0,70,'lead','grounded in connected channel data',"
                 " '[{\"key\":\"leads_7d\",\"label\":\"Leads (7 days)\",\"value\":\"5\"}]'::jsonb,"
                 " 'May improve engagement','creative_generation',:fp,:ts,:ts)"),
            {"i": rec, "o": org, "b": brand, "u": str(user), "fp": f"creative:{job}:content:{rid}:v1", "ts": now},
        )
        sel_cols = (", selected_variant_key, selected_by_user_id, selected_at" if selected else "")
        sel_vals = (", 'output.variants.2', :u2, :ts2" if selected else "")
        params: dict[str, object] = {"i": cr, "o": org, "b": brand, "r": rec, "j": job, "rid": rid}
        if selected:
            params["u2"] = user
            params["ts2"] = now
        await s.execute(
            text("INSERT INTO creative_recommendation "
                 "(id, organization_id, brand_id, advisor_recommendation_id, generation_job_id, "
                 f" result_kind, result_id, recommended_variant_key, status, schema_version{sel_cols}) "
                 f"VALUES (:i,:o,:b,:r,:j,'content',:rid,'output.primary','ready',1{sel_vals})"),
            params,
        )
    return Seed(org=org, brand=brand, user=user, job=job, rid=rid, rec=rec, cr=cr)


async def _cleanup(d: Seed):
    async with SessionLocal() as s:
        # CASCADE removes brand/job/advisor_rec/creative_rec; then the org's owner user.
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": d.org})
        await s.execute(text("DELETE FROM users WHERE id=:u"), {"u": d.user})
        await s.commit()


async def _counts(s, job):
    def q(sql, **kw):
        return s.execute(text(sql), kw)
    return {
        "cr": (await q("SELECT count(*) FROM creative_recommendation WHERE generation_job_id=:j", j=job)).scalar_one(),
        "ar": (await q("SELECT count(*) FROM advisor_recommendations WHERE source_fingerprint LIKE :p", p=f"creative:{job}%")).scalar_one(),
        "qr": (await q("SELECT count(*) FROM quota_reservation WHERE generation_job_id=:j", j=job)).scalar_one(),
        "po": (await q("SELECT count(*) FROM provider_operations WHERE generation_job_id=:j", j=job)).scalar_one(),
        "st": (await q("SELECT status FROM generation_jobs WHERE id=:j", j=job)).scalar_one(),
    }


# ---------------------------------------------------------------------
#  Availability states + contract.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_completed_with_recommendation_returns_contract():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        resp = await gen_router.get_generation_recommendation(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    assert resp.available and resp.state == "available"
    v = resp.recommendation
    assert v is not None
    assert v.verdict == "OK"
    assert v.confidence == 70  # == persisted parent.confidence (not fabricated)
    assert v.recommendation == "Recommendation for your generated content"
    assert [e.key for e in v.evidence] == ["leads_7d"]
    assert v.business_impact_category == "lead"
    assert v.recommended_variant is not None and v.recommended_variant.variant_key == "output.primary"
    assert v.selected_variant is None  # selection not auto-populated
    assert v.confidence_reason is None and v.evidence_source is None
    assert v.next_action is None and v.alternatives == []
    assert v.human_approval_required is True and v.approval_status == "not_required"
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_selected_variant_surfaced_separately():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], selected=True)
        await s.commit()
    async with SessionLocal() as s:
        resp = await gen_router.get_generation_recommendation(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    v = resp.recommendation
    assert v is not None
    assert v.recommended_variant is not None and v.recommended_variant.variant_key == "output.primary"
    assert v.selected_variant is not None and v.selected_variant.variant_key == "output.variants.2"
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_completed_without_recommendation_is_not_generated():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], with_rec=False)
        await s.commit()
    async with SessionLocal() as s:
        resp = await gen_router.get_generation_recommendation(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    assert not resp.available and resp.state == "not_generated" and resp.recommendation is None
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_pending_job_state():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], status="running", with_rec=False)
        await s.commit()
    async with SessionLocal() as s:
        resp = await gen_router.get_generation_recommendation(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    assert not resp.available and resp.state == "generation_pending"
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_failed_job_preserves_failure_semantics():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], status="failed", with_rec=False)
        await s.commit()
    async with SessionLocal() as s:
        resp = await gen_router.get_generation_recommendation(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    assert not resp.available and resp.state == "generation_failed"
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Tenant isolation.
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
            await gen_router.get_generation_recommendation(job_id=d.job, session=s, tenant=foreign)
    assert ei.value.status_code == 404
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_inconsistent_parent_ownership_fails_safe():
    """If the parent recommendation's org does not match, the read must not expose
    partial data — it reports not_generated rather than leaking the extension."""
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        other = await _seed(s, uuid.uuid4().hex[:8], with_rec=False)  # a real second org
        await s.commit()
        # Re-home the parent recommendation to a DIFFERENT real org (FK-valid) →
        # the read's parent org/brand filter no longer matches → must fail safe.
        await s.execute(
            text("UPDATE advisor_recommendations SET organization_id=:x, brand_id=:xb WHERE id=:r"),
            {"x": other.org, "xb": other.brand, "r": d.rec})
        await s.commit()
    async with SessionLocal() as s:
        resp = await gen_router.get_generation_recommendation(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    assert not resp.available and resp.state == "not_generated" and resp.recommendation is None
    await _cleanup(d)
    await _cleanup(other)


# ---------------------------------------------------------------------
#  Embedded snapshot + read-only guarantees.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_embedded_snapshot_present_and_absent():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        job_resp = await gen_router.get_generation_job(
            job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    assert job_resp.recommendation is not None and job_resp.recommendation.confidence == 70
    assert str(job_resp.id) == str(d.job) and job_resp.status == "completed"
    async with SessionLocal() as s:
        d2 = await _seed(s, uuid.uuid4().hex[:8], with_rec=False)
        await s.commit()
    async with SessionLocal() as s:
        jr2 = await gen_router.get_generation_job(
            job_id=d2.job, session=s, tenant=_ctx(d2.org, d2.brand, d2.user))
    assert jr2.recommendation is None and jr2.status == "completed"
    await _cleanup(d)
    await _cleanup(d2)


@requires_pg
@pytest.mark.asyncio
async def test_read_is_side_effect_free():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        before = await _counts(s, d.job)
    async with SessionLocal() as s:
        await gen_router.get_generation_recommendation(job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    async with SessionLocal() as s:
        await gen_router.get_generation_job(job_id=d.job, session=s, tenant=_ctx(d.org, d.brand, d.user))
    async with SessionLocal() as s:
        after = await _counts(s, d.job)
    assert after == before
    assert after["cr"] == 1 and after["ar"] == 1 and after["qr"] == 0 and after["po"] == 0
    assert after["st"] == "completed"
    await _cleanup(d)
