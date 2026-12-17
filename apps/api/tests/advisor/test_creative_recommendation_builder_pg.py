"""P0-5C.2 — CreativeRecommendationBuilder tests (disposable PG; providers stubbed).

Covers evidence grounding (OK / INSUFFICIENT_EVIDENCE), evidence-capped confidence,
no fabricated numbers, cross-tenant ownership rejection, idempotency + concurrency,
preservation of a user selection, and generation isolation (a recommendation
failure never touches the job/asset/quota/provider-ops). gather_intelligence_signals
is stubbed (grounding has its own tests) so the builder's own logic is under test.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.advisor import creative_recommendation_builder as builder
from aicmo.modules.advisor.schemas import DataSourceRef
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


def _ctx(org, brand, user) -> TenantContext:
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=brand,
        member_id=user, role_slugs=frozenset(), permissions=frozenset(),
    )


async def _seed(s, tag: str, *, kind="strategy", status="completed", with_profile=True,
                result_id=None):
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job, rid = uuid.uuid4(), (result_id or uuid.uuid4())
    now = datetime.now(UTC)
    await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                    {"i": user, "c": f"bld{tag}", "e": f"{tag}@bld.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"bo{tag}", "n": "O", "o": user})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                         "VALUES (:i,:o,:s,:n,:u)"), {"i": brand, "o": org, "s": f"bb{tag}", "n": "B", "u": user})
    if with_profile:
        await s.execute(
            text("INSERT INTO business_profiles "
                 "(id, organization_id, brand_id, user_id, business_name, industry, target_audience, "
                 " brand_tone, competitors, goals, preferred_platforms) "
                 "VALUES (:i,:o,:b,:u,'Biz','retail','local shoppers nearby','friendly',"
                 "'[]'::jsonb,'[\"more leads\"]'::jsonb,'[\"instagram\"]'::jsonb)"),
            {"i": uuid.uuid4(), "o": org, "b": brand, "u": str(user)},
        )
    await s.execute(
        text("INSERT INTO generation_jobs "
             "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload, "
             " result_content_id, started_at, finished_at) "
             "VALUES (:i,:o,:b,:u,:k,:st,'{}'::jsonb,:rid,:ts,:ts)"),
        {"i": job, "o": org, "b": brand, "u": user, "k": kind, "st": status, "rid": rid, "ts": now},
    )
    return org, brand, user, job, rid


def _signals_ok():
    # connectors + content-intel → _confidence_cap == 70 (deterministic, evidence-derived).
    return SimpleNamespace(
        brain_complete=True, activity_signals=2,
        has_outcomes=False, has_connectors=True, has_content_intel=True, has_lead_intel=False,
        data_sources=[DataSourceRef(key="leads_7d", label="Leads (7 days)", value="5")],
        setup_steps=[],
    )


def _signals_thin():
    return SimpleNamespace(
        brain_complete=True, activity_signals=0,
        has_outcomes=False, has_connectors=False, has_content_intel=False, has_lead_intel=False,
        data_sources=[], setup_steps=["Connect a channel", "Publish a lead page"],
    )


async def _stub_signals(monkeypatch, factory):
    async def _fake(session, *, profile, tenant=None, brand_id=None):
        return factory()
    monkeypatch.setattr(builder, "gather_intelligence_signals", _fake)


async def _count(s, table, job):
    return (await s.execute(
        text(f"SELECT count(*) FROM {table} WHERE generation_job_id=:j"), {"j": job}
    )).scalar_one()


async def _cleanup(org):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE email LIKE '%@bld.local'"))
        await s.commit()


# ---------------------------------------------------------------------
#  Evidence grounding + confidence.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_valid_grounded_recommendation_persists(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        res = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    assert res.verdict == "OK" and res.created and res.confidence == 70  # cap for connectors-only+activity
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 1
        # Parent persisted with the capped confidence (not an arbitrary number).
        conf = (await s.execute(
            text("SELECT confidence FROM advisor_recommendations WHERE id=:i"),
            {"i": res.advisor_recommendation_id})).scalar_one()
        assert conf == 70
        # No fabricated numeric projection in the expected_result.
        er = (await s.execute(
            text("SELECT expected_result FROM advisor_recommendations WHERE id=:i"),
            {"i": res.advisor_recommendation_id})).scalar_one()
        assert not any(ch.isdigit() for ch in er)
        # Selection is NOT auto-populated by the AI recommendation.
        sel = (await s.execute(
            text("SELECT selected_variant_key FROM creative_recommendation WHERE id=:i"),
            {"i": res.creative_recommendation_id})).scalar_one()
        assert sel is None
    await _cleanup(org)


@requires_pg
@pytest.mark.asyncio
async def test_insufficient_evidence_persists_nothing(monkeypatch):
    await _stub_signals(monkeypatch, _signals_thin)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        res = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    assert res.verdict == "INSUFFICIENT_EVIDENCE" and not res.created
    assert res.limitations  # explains the limitation
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 0
    await _cleanup(org)


@requires_pg
@pytest.mark.asyncio
async def test_no_profile_is_insufficient_evidence(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)  # should never be reached
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8], with_profile=False)
        await s.commit()
    async with SessionLocal() as s:
        res = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    assert res.verdict == "INSUFFICIENT_EVIDENCE" and not res.created
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 0
    await _cleanup(org)


# ---------------------------------------------------------------------
#  Ownership.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_job_rejected(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, _brand, _user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    # A different tenant (foreign org/brand) must be rejected — never trust caller IDs.
    foreign = _ctx(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    async with SessionLocal() as s:
        res = await builder.build_for_job(s, tenant=foreign, job_id=job)
    assert res.verdict == "INSUFFICIENT_EVIDENCE" and res.category == builder.CAT_INVALID_OWNERSHIP
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 0
    await _cleanup(org)


@requires_pg
@pytest.mark.asyncio
async def test_missing_result_row_rejected(monkeypatch):
    """A content job whose generated_content row does not belong to the brand →
    result-ownership check fails closed (defense-in-depth)."""
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8], kind="content")
        await s.commit()  # no generated_content row seeded → ownership check fails
    async with SessionLocal() as s:
        res = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    assert res.category == builder.CAT_INVALID_OWNERSHIP
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 0
    await _cleanup(org)


# ---------------------------------------------------------------------
#  Idempotency + concurrency + preservation.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_duplicate_invocation_is_idempotent(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        r1 = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    async with SessionLocal() as s:
        r2 = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    assert r1.created and not r2.created and r2.category == builder.CAT_IDEMPOTENT_NOOP
    assert r1.creative_recommendation_id == r2.creative_recommendation_id
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 1
    await _cleanup(org)


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_invocation_safe(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()

    async def _one():
        async with SessionLocal() as s:
            return await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)

    await asyncio.gather(_one(), _one(), _one())
    async with SessionLocal() as s:
        assert await _count(s, "creative_recommendation", job) == 1  # exactly one
    await _cleanup(org)


@requires_pg
@pytest.mark.asyncio
async def test_existing_selection_is_preserved(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        r1 = await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    # Simulate a user selecting a variant.
    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE creative_recommendation SET selected_variant_key='output.variants.2', "
                 "selected_by_user_id=:u, selected_at=now() WHERE id=:i"),
            {"u": user, "i": r1.creative_recommendation_id})
        await s.commit()
    # Re-run the builder — must NOT overwrite the selection.
    async with SessionLocal() as s:
        await builder.build_for_job(s, tenant=_ctx(org, brand, user), job_id=job)
    async with SessionLocal() as s:
        sel = (await s.execute(
            text("SELECT selected_variant_key FROM creative_recommendation WHERE id=:i"),
            {"i": r1.creative_recommendation_id})).scalar_one()
    assert sel == "output.variants.2"
    await _cleanup(org)


# ---------------------------------------------------------------------
#  Generation isolation.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_builder_failure_never_touches_generation(monkeypatch):
    """try_build_for_job swallows a builder failure; the job + asset + quota +
    provider-ops are untouched (no rollback of the generation)."""
    async def _boom(session, *, profile, tenant=None, brand_id=None):
        raise RuntimeError("grounding exploded")
    monkeypatch.setattr(builder, "gather_intelligence_signals", _boom)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    # Best-effort entrypoint must not raise.
    await builder.try_build_for_job(_ctx(org, brand, user), job)
    async with SessionLocal() as s:
        # Job still completed; no recommendation; no quota/provider-op created.
        st = (await s.execute(text("SELECT status FROM generation_jobs WHERE id=:j"), {"j": job})).scalar_one()
        assert st == "completed"
        assert await _count(s, "creative_recommendation", job) == 0
        assert await _count(s, "quota_reservation", job) == 0
        assert await _count(s, "provider_operations", job) == 0
    await _cleanup(org)


@requires_pg
@pytest.mark.asyncio
async def test_builder_success_does_not_alter_generation(monkeypatch):
    await _stub_signals(monkeypatch, _signals_ok)
    async with SessionLocal() as s:
        org, brand, user, job, _rid = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    await builder.try_build_for_job(_ctx(org, brand, user), job)
    async with SessionLocal() as s:
        st = (await s.execute(text("SELECT status FROM generation_jobs WHERE id=:j"), {"j": job})).scalar_one()
        assert st == "completed"
        assert await _count(s, "creative_recommendation", job) == 1
        # No extra quota consumed / provider op created by the recommendation.
        assert await _count(s, "quota_reservation", job) == 0
        assert await _count(s, "provider_operations", job) == 0
    await _cleanup(org)
