"""P0-6A — notification dispatcher (the channel delivery layer).

Turns a prepared notification (tenant + recipient user + category + channel +
rendered subject/body) into an actual, recorded delivery. Reuses existing
infrastructure only:

- preference matrix + locks (`notifications.service.is_channel_enabled`),
- the suppression list (`auth.suppression`),
- DM Tool's own SMTP transport (`email.smtp.send_email`) + its transient/permanent
  error classification,
- the ``notification_delivery`` table for history + idempotency.

Guarantees:
- **No duplicate delivery.** ``dedup_key`` is UNIQUE; the claim uses
  ``INSERT … ON CONFLICT DO NOTHING``, and the actual send is gated by a
  lock-free compare-and-swap on ``attempts`` so that, even under concurrent
  duplicate jobs, **exactly one** send happens per key — while a genuine retry
  of a transient failure can still re-attempt.
- **Never pretends to send.** An unconfigured channel, a disabled preference, or
  a suppressed recipient is recorded as a terminal ``skipped``/``suppressed`` row
  — never a false ``sent``.
- **Recipient is server-derived.** The caller passes the user's OWN account
  email; the dispatcher never accepts a third-party address.
- Message bodies, tokens and SMTP credentials are never persisted or logged.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import structlog
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.auth.suppression import is_email_suppressed
from aicmo.config import Settings
from aicmo.email import smtp
from aicmo.modules.notifications import service as pref_service
from aicmo.modules.notifications.models import NotificationDelivery
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()


class NotificationRetryError(RuntimeError):
    """Raised on a TRANSIENT delivery failure so the enclosing ARQ job retries.
    The delivery row stays ``queued`` with an incremented attempt count."""


async def _claim(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    user_id: uuid.UUID,
    category: str,
    channel: str,
    dedup_key: str,
    recipient: str | None,
    subject: str | None,
    status: str,
) -> tuple[NotificationDelivery, bool]:
    """Idempotent claim: insert the delivery row, or return the existing one.
    Returns ``(row, is_new)``. ``is_new`` is True only for the INSERTER."""
    ins = (
        pg_insert(NotificationDelivery)
        .values(
            organization_id=tenant.organization_id,
            brand_id=tenant.brand_id,
            user_id=user_id,
            category=category,
            channel=channel,
            dedup_key=dedup_key,
            status=status,
            recipient=recipient,
            subject=subject,
        )
        .on_conflict_do_nothing(index_elements=["dedup_key"])
        .returning(NotificationDelivery.id)
    )
    new_id = (await session.execute(ins)).scalar_one_or_none()
    if new_id is not None:
        row = await session.get(NotificationDelivery, new_id)
        assert row is not None
        return row, True
    # Conflict — the row already exists (prior run / retry / concurrent duplicate).
    # Re-read it tenant-scoped (the dedup_key is globally unique, but we never
    # cross tenants: a key always encodes its own tenant's ids).
    row = await session.scalar(
        select(NotificationDelivery).where(
            NotificationDelivery.dedup_key == dedup_key,
            NotificationDelivery.organization_id == tenant.organization_id,
        )
    )
    assert row is not None
    return row, False


async def _try_own_attempt(session: AsyncSession, row: NotificationDelivery) -> bool:
    """Lock-free compare-and-swap claim of the NEXT send attempt. Returns True iff
    THIS caller won the right to send (so concurrent duplicates can't double-send).
    A later retry re-wins because it matches the new attempt count."""
    cur = row.attempts
    res = await session.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.id == row.id,
            NotificationDelivery.status == "queued",
            NotificationDelivery.attempts == cur,
        )
        .values(attempts=cur + 1, updated_at=datetime.now(UTC))
        .returning(NotificationDelivery.id)
    )
    won = res.scalar_one_or_none() is not None
    if won:
        await session.refresh(row)
    return won


async def _finalize(
    session: AsyncSession,
    row: NotificationDelivery,
    *,
    status: str,
    last_error: str | None = None,
    sent: bool = False,
) -> None:
    row.status = status
    if last_error is not None:
        row.last_error = last_error[:500]
    if sent:
        row.sent_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(row)


async def deliver(
    session: AsyncSession,
    settings: Settings,
    *,
    tenant: TenantContext,
    user_id: uuid.UUID,
    recipient_email: str,
    category: str,
    channel: str,
    subject: str,
    html: str,
    dedup_key: str,
    enforce_preference: bool = True,
) -> NotificationDelivery:
    """Deliver one notification and return its authoritative delivery record.

    The outcome is ``row.status`` (sent / skipped / suppressed / failed). Raises
    :class:`NotificationRetryError` only on a transient channel failure (the caller's
    ARQ job then retries); all permanent outcomes are recorded, not raised."""
    # --- terminal pre-checks (recorded honestly, never a send) ---
    if enforce_preference and not await pref_service.is_channel_enabled(
        session, user_id=user_id, organization_id=tenant.organization_id, category=category, channel=channel
    ):
        row, _ = await _claim(
            session, tenant=tenant, user_id=user_id, category=category, channel=channel,
            dedup_key=dedup_key, recipient=recipient_email, subject=subject, status="skipped",
        )
        if row.status == "queued":  # pre-existing from a prior enabled run
            await _finalize(session, row, status="skipped", last_error="preference_off")
        return row

    if channel != "email" or not smtp.smtp_configured(settings):
        row, _ = await _claim(
            session, tenant=tenant, user_id=user_id, category=category, channel=channel,
            dedup_key=dedup_key, recipient=recipient_email, subject=subject, status="skipped",
        )
        if row.status == "queued":
            await _finalize(session, row, status="skipped", last_error="channel_unconfigured")
        return row

    if await is_email_suppressed(session, recipient_email):
        row, _ = await _claim(
            session, tenant=tenant, user_id=user_id, category=category, channel=channel,
            dedup_key=dedup_key, recipient=recipient_email, subject=subject, status="suppressed",
        )
        if row.status == "queued":
            await _finalize(session, row, status="suppressed", last_error="recipient_suppressed")
        return row

    # --- claim + exactly-once send ---
    row, _is_new = await _claim(
        session, tenant=tenant, user_id=user_id, category=category, channel=channel,
        dedup_key=dedup_key, recipient=recipient_email, subject=subject, status="queued",
    )
    if row.status != "queued":
        return row  # already terminal (sent/failed/suppressed/skipped) — idempotent no-op
    if not await _try_own_attempt(session, row):
        return row  # a concurrent worker owns this attempt — never double-send

    try:
        await smtp.send_email(settings, to=recipient_email, subject=subject, html=html)
    except smtp.SmtpNotConfiguredError:
        await _finalize(session, row, status="skipped", last_error="channel_unconfigured")
        return row
    except Exception as exc:  # classify SMTP / transport failures
        if smtp.is_recipient_rejection(exc):
            await _finalize(session, row, status="failed", last_error="recipient_rejected")
            return row
        if smtp.is_transient_smtp_error(exc):
            # Keep the row queued; record the error; let the ARQ job retry.
            row.last_error = str(exc)[:500]
            await session.flush()
            log.warning("notification.deliver.transient", category=category, attempts=row.attempts)
            raise NotificationRetryError("transient delivery failure") from exc
        await _finalize(session, row, status="failed", last_error=str(exc))
        return row

    await _finalize(session, row, status="sent", sent=True)
    log.info("notification.deliver.sent", category=category, channel=channel, attempts=row.attempts)
    return row


async def list_deliveries(
    session: AsyncSession,
    *,
    tenant: TenantContext,
    user_id: uuid.UUID,
    limit: int = 50,
) -> list[NotificationDelivery]:
    """A user's own recent delivery history (tenant-scoped, newest first)."""
    stmt = (
        select(NotificationDelivery)
        .where(
            NotificationDelivery.organization_id == tenant.organization_id,
            NotificationDelivery.user_id == user_id,
        )
        .order_by(NotificationDelivery.created_at.desc())
        .limit(max(1, min(limit, 200)))
    )
    return list((await session.execute(stmt)).scalars().all())
