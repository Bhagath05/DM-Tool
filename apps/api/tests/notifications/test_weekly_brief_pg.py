"""P0-6A — scheduled weekly-brief cron + job (disposable PG).

Verifies the cron fans out one brief per eligible brand owner (and ONLY verified,
active recipients), honors the SMTP/kill-switch gates, and that the job builds +
delivers the grounded brief idempotently per week, honoring pause.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.notifications import tasks
from aicmo.queue.enqueue import TENANT_KW, TenantEnvelope
from aicmo.tenancy.context import TenantContext


def _pg() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg(), reason="needs real Postgres")


class _FakePool:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, function_name, *args, **kwargs):
        self.jobs.append((function_name, kwargs.get("_job_id")))
        return SimpleNamespace(job_id=kwargs.get("_job_id"))


class _Sender:
    def __init__(self):
        self.calls = 0

    async def __call__(self, settings, *, to, subject, html):
        self.calls += 1


def _fake_plan():
    return SimpleNamespace(
        headline="Grow your leads", week_focus="Publish a lead page",
        actions=[SimpleNamespace(action_title="Publish a lead page", why="No lead page yet.",
                                 expected_result="5-10 leads", confidence=70, estimated_time="3 hours")],
        skip_this_week=[],
    )


async def _seed(s, tag, *, verified=True, with_profile=True):
    user, org, brand, prof = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ver = "now()" if verified else "NULL"
    await s.execute(text(f"INSERT INTO users (id, clerk_user_id, email, status, email_verified_at) "
                         f"VALUES (:i,:c,:e,'active',{ver})"),
                    {"i": user, "c": f"wb{tag}", "e": f"{tag}@wb.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id, status) "
                         "VALUES (:i,:s,:n,:o,'active')"), {"i": org, "s": f"wbo{tag}", "n": "O", "o": user})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id, status) "
                         "VALUES (:i,:o,:s,:n,:u,'active')"),
                    {"i": brand, "o": org, "s": f"wbb{tag}", "n": "B", "u": user})
    if with_profile:
        await s.execute(
            text("INSERT INTO business_profiles (id, organization_id, brand_id, user_id, business_name, "
                 " industry, target_audience, brand_tone, goals, preferred_platforms) "
                 "VALUES (:i,:o,:b,:u,'Acme Coffee','retail','local coffee drinkers who value speed',"
                 " 'friendly', CAST(:g AS jsonb), CAST(:p AS jsonb))"),
            {"i": prof, "o": org, "b": brand, "u": str(user),
             "g": json.dumps(["leads"]), "p": json.dumps(["instagram"])},
        )
    return SimpleNamespace(user=user, org=org, brand=brand, email=f"{tag}@wb.local")


async def _cleanup(*ds):
    async with SessionLocal() as s:
        for d in ds:
            await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": d.org})
            await s.execute(text("DELETE FROM users WHERE id=:u"), {"u": d.user})
        await s.commit()


def _envelope(d) -> dict:
    tenant = TenantContext(
        user_id=str(d.user), user_uuid=d.user, organization_id=d.org, brand_id=d.brand,
        member_id=uuid.UUID(int=0), role_slugs=frozenset(), permissions=frozenset(),
    )
    return TenantEnvelope.from_context(tenant).to_payload()


async def _delivery_count(user, status=None):
    async with SessionLocal() as s:
        q = "SELECT count(*) FROM notification_delivery WHERE user_id=:u"
        params = {"u": user}
        if status:
            q += " AND status=:s"
            params["s"] = status
        return (await s.execute(text(q), params)).scalar_one()


# ---------------------------------------------------------------------
#  Cron fan-out
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_cron_skips_when_smtp_unconfigured(monkeypatch):
    monkeypatch.setattr("aicmo.email.smtp.smtp_configured", lambda s: False)
    res = await tasks.enqueue_weekly_brief_cron({"redis": _FakePool()})
    assert res["status"] == "skipped_no_smtp" and res["enqueued"] == 0


@requires_pg
@pytest.mark.asyncio
async def test_cron_fans_out_only_to_verified_active_owners(monkeypatch):
    monkeypatch.setattr("aicmo.email.smtp.smtp_configured", lambda s: True)
    async with SessionLocal() as s:
        d1 = await _seed(s, uuid.uuid4().hex[:8], verified=True)
        d2 = await _seed(s, uuid.uuid4().hex[:8], verified=True)
        d3 = await _seed(s, uuid.uuid4().hex[:8], verified=False)  # unverified → excluded
        await s.commit()
    pool = _FakePool()
    res = await tasks.enqueue_weekly_brief_cron({"redis": pool})
    assert res["status"] == "ok"
    enqueued_brands = {jid.split(":")[1] for _, jid in pool.jobs}
    assert str(d1.brand) in enqueued_brands and str(d2.brand) in enqueued_brands
    assert str(d3.brand) not in enqueued_brands  # unverified owner not briefed
    await _cleanup(d1, d2, d3)


# ---------------------------------------------------------------------
#  Job delivery
# ---------------------------------------------------------------------
@requires_pg
@pytest.mark.asyncio
async def test_job_delivers_and_is_idempotent_per_week(monkeypatch):
    sender = _Sender()
    monkeypatch.setattr("aicmo.email.smtp.smtp_configured", lambda s: True)
    monkeypatch.setattr("aicmo.email.smtp.send_email", sender)

    async def _fake_build(session, *, profile, tenant):
        return _fake_plan()

    monkeypatch.setattr(tasks, "build_weekly_plan", _fake_build)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()

    r1 = await tasks.send_weekly_brief({}, **{TENANT_KW: _envelope(d)})
    assert r1["status"] == "sent" and sender.calls == 1
    assert await _delivery_count(d.user, "sent") == 1
    # Re-run same week → idempotent (dedup_key), no second email.
    r2 = await tasks.send_weekly_brief({}, **{TENANT_KW: _envelope(d)})
    assert r2["status"] == "sent" and sender.calls == 1
    assert await _delivery_count(d.user) == 1
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_job_no_profile_is_skipped(monkeypatch):
    monkeypatch.setattr("aicmo.email.smtp.smtp_configured", lambda s: True)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8], with_profile=False)
        await s.commit()
    res = await tasks.send_weekly_brief({}, **{TENANT_KW: _envelope(d)})
    assert res["status"] == "no_profile"
    assert await _delivery_count(d.user) == 0
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_job_respects_paused_preference(monkeypatch):
    sender = _Sender()
    monkeypatch.setattr("aicmo.email.smtp.smtp_configured", lambda s: True)
    monkeypatch.setattr("aicmo.email.smtp.send_email", sender)

    async def _fake_build(session, *, profile, tenant):
        return _fake_plan()

    monkeypatch.setattr(tasks, "build_weekly_plan", _fake_build)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        from aicmo.modules.notifications import service as pref_service
        await pref_service.set_weekly_brief_paused(s, user_id=d.user, organization_id=d.org, paused=True)
        await s.commit()
    res = await tasks.send_weekly_brief({}, **{TENANT_KW: _envelope(d)})
    assert res["status"] == "skipped" and sender.calls == 0
    await _cleanup(d)
