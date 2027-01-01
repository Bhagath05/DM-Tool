"""P0-5E.3 — creative-variant human approval security (disposable PG).

Reuses agent_action_approvals. Covers fingerprint binding of the selected variant,
stale-proposal rejection, separation of duties, dedup (incl. concurrency), decision
locking, tenant isolation, and the strict approval≠execution boundary (nothing is
ever published/executed).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.advisor import creative_recommendation_approval as cra
from aicmo.modules.agent_actions import service as approval_service
from aicmo.modules.agent_actions.enums import ApprovalStatus
from aicmo.tenancy.context import TenantContext


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")

_OUTPUT = {"cta_variants": ["A", "B", "C"]}


def _ctx(org, brand, user) -> TenantContext:
    # In production the endpoint's require_permission resolves these into the
    # context before the service runs; constructed here for direct service calls.
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=brand,
        member_id=user, role_slugs=frozenset(),
        permissions=frozenset({"content.create", "content.edit", "settings.manage"}),
    )


async def _seed(s, tag, *, selected: str | None = "output.cta_variants.0"):
    org, brand = uuid.uuid4(), uuid.uuid4()
    requester, reviewer = uuid.uuid4(), uuid.uuid4()
    prof, content, job, rec, cr = (uuid.uuid4() for _ in range(5))
    now = datetime.now(UTC)
    for u, tg in ((requester, f"r{tag}"), (reviewer, f"v{tag}")):
        await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                        {"i": u, "c": tg, "e": f"{tg}@ap.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"apo{tag}", "n": "O", "o": requester})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                         "VALUES (:i,:o,:s,:n,:u)"), {"i": brand, "o": org, "s": f"apb{tag}", "n": "B", "u": requester})
    await s.execute(
        text("INSERT INTO business_profiles (id, organization_id, brand_id, user_id, business_name, "
             " industry, target_audience, brand_tone) "
             "VALUES (:i,:o,:b,:u,'Biz','retail','local','friendly')"),
        {"i": prof, "o": org, "b": brand, "u": str(requester)},
    )
    await s.execute(
        text("INSERT INTO generated_content (id, organization_id, brand_id, user_id, business_profile_id, "
             " content_type, platform, goal, tone, strategy, output) "
             "VALUES (:i,:o,:b,:u,:p,'social_post','instagram','leads','friendly','{}'::jsonb, CAST(:out AS jsonb))"),
        {"i": content, "o": org, "b": brand, "u": str(requester), "p": prof, "out": json.dumps(_OUTPUT)},
    )
    await s.execute(
        text("INSERT INTO generation_jobs (id, organization_id, brand_id, created_by_user_id, kind, status, "
             " request_payload, result_content_id, started_at, finished_at) "
             "VALUES (:i,:o,:b,:u,'content','completed','{}'::jsonb,:rid,:ts,:ts)"),
        {"i": job, "o": org, "b": brand, "u": requester, "rid": content, "ts": now},
    )
    await s.execute(
        text("INSERT INTO advisor_recommendations (id, organization_id, brand_id, user_id, record_type, title, "
             " description, status, impact_score, confidence, source_surface, source_fingerprint, created_at, updated_at) "
             "VALUES (:i,:o,:b,:u,'recommendation_created','T','', 'not_started',0,70,'creative_generation',:fp,:ts,:ts)"),
        {"i": rec, "o": org, "b": brand, "u": str(requester), "fp": f"creative:{job}:content:{content}:v1", "ts": now},
    )
    sel_sql = ", selected_variant_key, selected_by_user_id, selected_at" if selected else ""
    sel_val = ", :sel, :su, :ts" if selected else ""
    params = {"i": cr, "o": org, "b": brand, "r": rec, "j": job, "rid": content}
    if selected:
        params |= {"sel": selected, "su": requester, "ts": now}
    await s.execute(
        text("INSERT INTO creative_recommendation (id, organization_id, brand_id, advisor_recommendation_id, "
             f" generation_job_id, result_kind, result_id, status, schema_version{sel_sql}) "
             f"VALUES (:i,:o,:b,:r,:j,'content',:rid,'ready',1{sel_val})"),
        params,
    )
    return SimpleNamespace(org=org, brand=brand, requester=requester, reviewer=reviewer, job=job, content=content, cr=cr)


async def _job(s, ctx, job_id):
    from aicmo.modules.generation import service as gen_service
    return await gen_service.get_job(s, tenant=ctx, job_id=job_id)


async def _set_selection(cr, key):
    async with SessionLocal() as s:
        await s.execute(text("UPDATE creative_recommendation SET selected_variant_key=:k, "
                             "selected_by_user_id=(SELECT selected_by_user_id FROM creative_recommendation WHERE id=:i), "
                             "selected_at=now() WHERE id=:i"), {"k": key, "i": cr})
        await s.commit()


async def _cleanup(d):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": d.org})
        await s.execute(text("DELETE FROM users WHERE email LIKE '%@ap.local'"))
        await s.commit()


async def _request(d, ctx=None):
    ctx = ctx or _ctx(d.org, d.brand, d.requester)
    async with SessionLocal() as s:
        job = await _job(s, ctx, d.job)
        row = await cra.request_variant_approval(s, tenant=ctx, job=job, request_id="rq")
        await s.commit()
        return row.id, row.action_fingerprint, row.status, row.requested_by_user_id


# ---------------------------------------------------------------------
#  Proposal creation + fingerprint binding.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_proposal_binds_selected_variant():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _fp1, st, req_by = await _request(d)
    assert st == ApprovalStatus.PENDING.value and str(req_by) == str(d.requester)
    async with SessionLocal() as s:
        ai = (await s.execute(text("SELECT action_input, tool_name FROM agent_action_approvals WHERE id=:i"),
                              {"i": aid})).first()
    assert ai is not None
    assert ai.tool_name == "publish_creative_variant"
    assert ai.action_input["variant_key"] == "output.cta_variants.0"
    assert ai.action_input["creative_recommendation_id"] == str(d.cr)
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_different_variant_different_fingerprint():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    _, fp_a, _, _ = await _request(d)
    await _set_selection(d.cr, "output.cta_variants.2")
    _, fp_b, _, _ = await _request(d)
    assert fp_a != fp_b  # the selected variant is part of the fingerprint
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_no_selection_rejected():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], selected=None)
        await s.commit()
    with pytest.raises(HTTPException) as ei:
        await _request(d)
    assert ei.value.status_code == 409
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_invalid_selected_variant_rejected():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], selected="output.cta_variants.9")
        await s.commit()
    with pytest.raises(HTTPException) as ei:
        await _request(d)
    assert ei.value.status_code == 409
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Deduplication (G2).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_duplicate_request_is_deduped():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    a1, _, _, _ = await _request(d)
    a2, _, _, _ = await _request(d)
    assert a1 == a2  # same active proposal returned
    async with SessionLocal() as s:
        n = (await s.execute(text("SELECT count(*) FROM agent_action_approvals WHERE brand_id=:b "
                                  "AND tool_name='publish_creative_variant' AND status='pending'"),
                             {"b": d.brand})).scalar_one()
    assert n == 1
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_duplicate_requests_create_one():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()

    async def _one():
        ctx = _ctx(d.org, d.brand, d.requester)
        async with SessionLocal() as s:
            job = await _job(s, ctx, d.job)
            row = await cra.request_variant_approval(s, tenant=ctx, job=job)
            await s.commit()
            return row.id

    ids = await asyncio.gather(_one(), _one(), _one(), return_exceptions=True)
    ok = [i for i in ids if isinstance(i, uuid.UUID)]
    async with SessionLocal() as s:
        n = (await s.execute(text("SELECT count(*) FROM agent_action_approvals WHERE brand_id=:b "
                                  "AND tool_name='publish_creative_variant' AND status='pending'"),
                             {"b": d.brand})).scalar_one()
    assert n == 1 and len(ok) >= 1  # exactly one active proposal under concurrency
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Separation of duties (G1) + decisions.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_self_approval_denied():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)
    async with SessionLocal() as s:
        with pytest.raises(approval_service.SelfApprovalError):
            await approval_service.approve(s, tenant=_ctx(d.org, d.brand, d.requester), approval_id=aid)
    async with SessionLocal() as s:
        st = (await s.execute(text("SELECT status FROM agent_action_approvals WHERE id=:i"), {"i": aid})).scalar_one()
    assert st == ApprovalStatus.PENDING.value  # no transition
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_different_reviewer_can_approve():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)
    async with SessionLocal() as s:
        row = await approval_service.approve(s, tenant=_ctx(d.org, d.brand, d.reviewer), approval_id=aid)
        await s.commit()
    assert row.status == ApprovalStatus.APPROVED.value
    assert str(row.decided_by_user_id) == str(d.reviewer)
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_requester_may_reject_own():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)
    async with SessionLocal() as s:
        row = await approval_service.reject(s, tenant=_ctx(d.org, d.brand, d.requester), approval_id=aid)
        await s.commit()
    assert row.status == ApprovalStatus.REJECTED.value  # rejection has no SoD
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Stale proposal (the core guarantee).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_changing_selection_invalidates_old_proposal():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)                 # proposal bound to variant .0
    await _set_selection(d.cr, "output.cta_variants.1")  # user changes selection to .1
    async with SessionLocal() as s:
        with pytest.raises(approval_service.ApprovalStateError):
            await approval_service.approve(s, tenant=_ctx(d.org, d.brand, d.reviewer), approval_id=aid)
    async with SessionLocal() as s:
        st = (await s.execute(text("SELECT status FROM agent_action_approvals WHERE id=:i"), {"i": aid})).scalar_one()
    assert st == ApprovalStatus.PENDING.value  # old proposal did NOT authorize the new variant; no transition
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Decision concurrency (G3).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_approve_approve_one_winner():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)

    async def _approve():
        async with SessionLocal() as s:
            try:
                await approval_service.approve(s, tenant=_ctx(d.org, d.brand, d.reviewer), approval_id=aid)
                await s.commit()
                return "ok"
            except approval_service.ApprovalStateError:
                return "rejected"

    res = await asyncio.gather(_approve(), _approve())
    assert sorted(res) == ["ok", "rejected"]  # exactly one winner
    async with SessionLocal() as s:
        n = (await s.execute(text("SELECT count(*) FROM audit_events WHERE action='agent_action.approved' "
                                  "AND target_id=:t"), {"t": aid})).scalar_one()
        st = (await s.execute(text("SELECT status FROM agent_action_approvals WHERE id=:i"), {"i": aid})).scalar_one()
    assert n == 1 and st == ApprovalStatus.APPROVED.value  # exactly one decision + one audit event
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_approve_reject_single_terminal():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)

    async def _decide(kind):
        async with SessionLocal() as s:
            try:
                if kind == "a":
                    await approval_service.approve(s, tenant=_ctx(d.org, d.brand, d.reviewer), approval_id=aid)
                else:
                    await approval_service.reject(s, tenant=_ctx(d.org, d.brand, d.reviewer), approval_id=aid)
                await s.commit()
                return kind
            except approval_service.ApprovalStateError:
                return "blocked"

    res = await asyncio.gather(_decide("a"), _decide("r"))
    assert "blocked" in res  # one decision won, the other was blocked
    async with SessionLocal() as s:
        st = (await s.execute(text("SELECT status FROM agent_action_approvals WHERE id=:i"), {"i": aid})).scalar_one()
    assert st in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value)
    await _cleanup(d)


# ---------------------------------------------------------------------
#  Tenant isolation + execution boundary.
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_approval_is_404():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)
    async with SessionLocal() as s:
        with pytest.raises(approval_service.ApprovalNotFoundError):
            await approval_service.approve(
                s, tenant=_ctx(uuid.uuid4(), uuid.uuid4(), uuid.uuid4()), approval_id=aid)
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_approval_never_executes_or_publishes():
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    aid, _, _, _ = await _request(d)
    async with SessionLocal() as s:
        row = await approval_service.approve(s, tenant=_ctx(d.org, d.brand, d.reviewer), approval_id=aid)
        await s.commit()
    assert row.status == ApprovalStatus.APPROVED.value
    assert row.status != ApprovalStatus.EXECUTED.value
    assert row.executed_at is None
    # No execution/publishing side effects.
    async with SessionLocal() as s:
        quota = (await s.execute(text("SELECT count(*) FROM quota_reservation WHERE generation_job_id=:j"),
                                 {"j": d.job})).scalar_one()
        pops = (await s.execute(text("SELECT count(*) FROM provider_operations WHERE generation_job_id=:j"),
                                {"j": d.job})).scalar_one()
        executed = (await s.execute(text("SELECT count(*) FROM audit_events WHERE action='agent_action.executed' "
                                         "AND target_id=:t"), {"t": aid})).scalar_one()
    assert quota == 0 and pops == 0 and executed == 0
    await _cleanup(d)
