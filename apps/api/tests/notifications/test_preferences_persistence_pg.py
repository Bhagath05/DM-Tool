"""P0-6A.1 — regression: PUT /notifications/preferences must PERSIST.

Reproduces the original defect (the handler flushed but never committed, so the
change was rolled back on session close) by driving the real router handler and
re-reading in a FRESH session. Pre-fix these assertions fail (0 persisted rows);
post-fix they pass. Also pins tenant/user isolation and locked-cell coercion.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from aicmo.db.session import SessionLocal
from aicmo.modules.notifications import service
from aicmo.modules.notifications.router import update_preferences
from aicmo.modules.notifications.schemas import PreferenceUpdate, UpdatePreferencesPayload
from aicmo.tenancy.context import TenantContext


def _pg() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg(), reason="needs real Postgres")


def _ctx(org, user) -> TenantContext:
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=None,
        member_id=user, role_slugs=frozenset(), permissions=frozenset(),
    )


async def _seed_user_org(s, tag):
    user, org = uuid.uuid4(), uuid.uuid4()
    await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                    {"i": user, "c": f"pp{tag}", "e": f"{tag}@pp.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"ppo{tag}", "n": "O", "o": user})
    return user, org


async def _cleanup(org, user):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE id=:u"), {"u": user})
        await s.commit()


async def _stored_enabled(user, org, category, channel):
    async with SessionLocal() as s:
        return (await s.execute(
            text("SELECT enabled FROM notification_preference "
                 "WHERE user_id=:u AND organization_id=:o AND category=:c AND channel=:ch"),
            {"u": user, "o": org, "c": category, "ch": channel},
        )).scalar_one_or_none()


@requires_pg
@pytest.mark.asyncio
async def test_put_preferences_persists_across_sessions():
    async with SessionLocal() as s:
        user, org = await _seed_user_org(s, uuid.uuid4().hex[:8])
        await s.commit()
    # Drive the REAL handler (which now owns the commit), in its own session.
    async with SessionLocal() as s:
        matrix = await update_preferences(
            UpdatePreferencesPayload(updates=[
                PreferenceUpdate(category="weekly_digest", channel="email", enabled=False),
            ]),
            tenant=_ctx(org, user), session=s,
        )
    # Returned matrix reflects the change…
    cell = next(c for c in matrix.cells if c.category == "weekly_digest" and c.channel == "email")
    assert cell.enabled is False
    # …AND a FRESH session sees it persisted (the regression: pre-fix this was None).
    assert await _stored_enabled(user, org, "weekly_digest", "email") is False
    await _cleanup(org, user)


@requires_pg
@pytest.mark.asyncio
async def test_locked_cell_coerced_to_enabled_and_persisted():
    async with SessionLocal() as s:
        user, org = await _seed_user_org(s, uuid.uuid4().hex[:8])
        await s.commit()
    # Attempt to DISABLE a locked cell (billing_alert/email) → server coerces to True.
    async with SessionLocal() as s:
        await update_preferences(
            UpdatePreferencesPayload(updates=[
                PreferenceUpdate(category="billing_alert", channel="email", enabled=False),
            ]),
            tenant=_ctx(org, user), session=s,
        )
    assert await _stored_enabled(user, org, "billing_alert", "email") is True  # lock held + persisted
    await _cleanup(org, user)


@requires_pg
@pytest.mark.asyncio
async def test_preferences_are_user_isolated():
    async with SessionLocal() as s:
        ua, oa = await _seed_user_org(s, uuid.uuid4().hex[:8])
        ub, ob = await _seed_user_org(s, uuid.uuid4().hex[:8])
        await s.commit()
    # User A disables weekly_digest/email.
    async with SessionLocal() as s:
        await update_preferences(
            UpdatePreferencesPayload(updates=[
                PreferenceUpdate(category="weekly_digest", channel="email", enabled=False),
            ]),
            tenant=_ctx(oa, ua), session=s,
        )
    # User B's matrix is UNAFFECTED (weekly_digest/email stays default-enabled).
    async with SessionLocal() as s:
        mb = await service.get_matrix(s, user_id=ub, organization_id=ob)
    cell = next(c for c in mb.cells if c.category == "weekly_digest" and c.channel == "email")
    assert cell.enabled is True  # default; A's change didn't leak to B
    assert await _stored_enabled(ub, ob, "weekly_digest", "email") is None  # no row for B
    await _cleanup(oa, ua)
    await _cleanup(ob, ub)
