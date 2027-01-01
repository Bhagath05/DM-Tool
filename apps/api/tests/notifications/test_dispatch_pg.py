"""P0-6A — notification dispatcher (disposable PG).

Verifies honest, exactly-once delivery: a real send is recorded ``sent``; an
unconfigured channel / disabled preference / suppressed recipient is recorded as
a terminal ``skipped``/``suppressed`` (never a false send); idempotency and
concurrency never double-deliver; a transient failure retries, a permanent one
fails closed.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from aicmo.auth.suppression import suppress_email
from aicmo.config import get_settings
from aicmo.db.session import SessionLocal
from aicmo.modules.notifications import dispatch
from aicmo.modules.notifications import service as pref_service
from aicmo.tenancy.context import TenantContext


def _pg() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg(), reason="needs real Postgres")


def _ctx(org, brand, user) -> TenantContext:
    return TenantContext(
        user_id=str(user), user_uuid=user, organization_id=org, brand_id=brand,
        member_id=user, role_slugs=frozenset(), permissions=frozenset(),
    )


async def _seed(s, tag):
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await s.execute(text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                    {"i": user, "c": f"nd{tag}", "e": f"{tag}@nd.local"})
    await s.execute(text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
                    {"i": org, "s": f"ndo{tag}", "n": "O", "o": user})
    await s.execute(text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                         "VALUES (:i,:o,:s,:n,:u)"), {"i": brand, "o": org, "s": f"ndb{tag}", "n": "B", "u": user})
    return SimpleNamespace(user=user, org=org, brand=brand, email=f"{tag}@nd.local")


async def _cleanup(d):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": d.org})
        await s.execute(text("DELETE FROM users WHERE id=:u"), {"u": d.user})
        await s.commit()


class _Sender:
    """Counts send_email calls; configurable to succeed or raise."""

    def __init__(self, exc: Exception | None = None):
        self.calls = 0
        self.exc = exc

    async def __call__(self, settings, *, to, subject, html):
        self.calls += 1
        await asyncio.sleep(0)  # yield so concurrent tasks interleave
        if self.exc is not None:
            raise self.exc


def _patch(monkeypatch, sender, *, configured=True, transient=False, rejection=False):
    monkeypatch.setattr(dispatch.smtp, "send_email", sender)
    monkeypatch.setattr(dispatch.smtp, "smtp_configured", lambda s: configured)
    monkeypatch.setattr(dispatch.smtp, "is_transient_smtp_error", lambda e: transient)
    monkeypatch.setattr(dispatch.smtp, "is_recipient_rejection", lambda e: rejection)


def _args(d, *, key="weekly_digest:email:k1"):
    return dict(
        tenant=_ctx(d.org, d.brand, d.user), user_id=d.user, recipient_email=d.email,
        category="weekly_digest", channel="email", subject="Your weekly brief",
        html="<p>hi</p>", dedup_key=key,
    )


@requires_pg
@pytest.mark.asyncio
async def test_sends_and_records(monkeypatch):
    sender = _Sender()
    _patch(monkeypatch, sender)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        row = await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    assert row.status == "sent" and row.sent_at is not None and sender.calls == 1
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_idempotent_second_call_does_not_resend(monkeypatch):
    sender = _Sender()
    _patch(monkeypatch, sender)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    for _ in range(2):
        async with SessionLocal() as s:
            await dispatch.deliver(s, get_settings(), **_args(d))
            await s.commit()
    assert sender.calls == 1  # the same dedup_key delivers exactly once
    async with SessionLocal() as s:
        n = (await s.execute(text("SELECT count(*) FROM notification_delivery WHERE dedup_key=:k"),
                             {"k": "weekly_digest:email:k1"})).scalar_one()
    assert n == 1
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_duplicates_send_exactly_once(monkeypatch):
    sender = _Sender()
    _patch(monkeypatch, sender)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()

    async def _one():
        async with SessionLocal() as s:
            await dispatch.deliver(s, get_settings(), **_args(d))
            await s.commit()

    await asyncio.gather(_one(), _one(), _one())
    assert sender.calls == 1  # exactly one send despite 3 concurrent attempts
    async with SessionLocal() as s:
        rows = (await s.execute(text("SELECT count(*), max(status) FROM notification_delivery WHERE dedup_key=:k"),
                                {"k": "weekly_digest:email:k1"})).first()
    assert rows[0] == 1 and rows[1] == "sent"
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_preference_off_is_skipped(monkeypatch):
    sender = _Sender()
    _patch(monkeypatch, sender)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        # Turn the weekly_digest/email preference OFF for this user.
        from aicmo.modules.notifications.schemas import PreferenceUpdate
        await pref_service.upsert_preferences(
            s, user_id=d.user, organization_id=d.org,
            updates=[PreferenceUpdate(category="weekly_digest", channel="email", enabled=False)],
        )
        await s.commit()
    async with SessionLocal() as s:
        row = await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    assert row.status == "skipped" and sender.calls == 0
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_unconfigured_channel_is_skipped_never_false_sent(monkeypatch):
    sender = _Sender()
    _patch(monkeypatch, sender, configured=False)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        row = await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    assert row.status == "skipped" and row.sent_at is None and sender.calls == 0
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_suppressed_recipient_is_not_emailed(monkeypatch):
    sender = _Sender()
    _patch(monkeypatch, sender)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await suppress_email(s, email=d.email, user_id=d.user, reason="hard_bounce", source="test")
        await s.commit()
    async with SessionLocal() as s:
        row = await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    assert row.status == "suppressed" and sender.calls == 0
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_transient_failure_retries_then_sends(monkeypatch):
    boom = _Sender(exc=RuntimeError("smtp timeout"))
    _patch(monkeypatch, boom, transient=True)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    # First attempt raises NotificationRetryError (ARQ would retry); row stays queued.
    async with SessionLocal() as s:
        with pytest.raises(dispatch.NotificationRetryError):
            await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    async with SessionLocal() as s:
        r = (await s.execute(text("SELECT status, attempts FROM notification_delivery WHERE dedup_key=:k"),
                             {"k": "weekly_digest:email:k1"})).first()
    assert r.status == "queued" and r.attempts == 1
    # Retry with a now-working sender → delivers.
    ok = _Sender()
    _patch(monkeypatch, ok, transient=False)
    async with SessionLocal() as s:
        row = await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    assert row.status == "sent" and ok.calls == 1 and row.attempts == 2
    await _cleanup(d)


@requires_pg
@pytest.mark.asyncio
async def test_recipient_rejection_fails_closed_no_retry(monkeypatch):
    boom = _Sender(exc=RuntimeError("550 no such user"))
    _patch(monkeypatch, boom, rejection=True)
    async with SessionLocal() as s:
        d = await _seed(s, uuid.uuid4().hex[:8])
        await s.commit()
    async with SessionLocal() as s:
        row = await dispatch.deliver(s, get_settings(), **_args(d))
        await s.commit()
    assert row.status == "failed" and row.sent_at is None
    await _cleanup(d)
