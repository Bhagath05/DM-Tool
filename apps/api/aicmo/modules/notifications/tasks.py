"""P0-6A — scheduled proactive AI Coach weekly brief.

A weekly cron fans out one brief job per active brand → its org owner (a verified
recipient), reusing the ARQ tenant-job harness (server-authored tenant envelope,
per-job RLS context, deterministic weekly job id for arq-level dedup). Each job
builds the grounded weekly plan (`coach.weekly.build_weekly_plan` — advisory,
read-only, with a heuristic fallback so no paid LLM call is required) and hands
it to the notifications dispatcher, which records the delivery and sends email.

No autonomous consequential action: the brief is advice emailed to the user's own
inbox. Nothing is published, scheduled, or spent. Preferences + pause/resume are
honored by the dispatcher.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.config import get_settings
from aicmo.db.session import SessionLocal
from aicmo.email import smtp
from aicmo.modules.coach.weekly import build_weekly_plan
from aicmo.modules.notifications import dispatch
from aicmo.modules.notifications.render import render_weekly_brief
from aicmo.modules.onboarding import service as onboarding_service
from aicmo.modules.onboarding.schemas import BusinessProfileResponse
from aicmo.modules.users.models import User
from aicmo.queue.context import tenant_job
from aicmo.queue.enqueue import TenantEnvelope, enqueue_tenant_job
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

WEEKLY_BRIEF_JOB = "send_weekly_brief"
_NIL_UUID = uuid.UUID(int=0)


def iso_week(now: datetime | None = None) -> str:
    """ISO year-week bucket (e.g. ``2026-W50``) — the brief's dedup period."""
    return (now or datetime.now(UTC)).strftime("%G-W%V")


async def _active_brief_recipients(
    session: AsyncSession,
) -> list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]]:
    """(brand_id, org_id, owner_user_id, owner_email) for every active brand whose
    org owner is an active, verified-email user. The recipient is always the
    owner's OWN account email — never a client- or model-supplied address."""
    rows = (
        await session.execute(
            text(
                "SELECT b.id, b.organization_id, o.owner_user_id, u.email "
                "FROM brands b "
                "JOIN organizations o ON o.id = b.organization_id "
                "JOIN users u ON u.id = o.owner_user_id "
                "WHERE b.status = 'active' AND o.status = 'active' AND u.status = 'active' "
                "AND u.email IS NOT NULL AND u.email_verified_at IS NOT NULL"
            )
        )
    ).all()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


async def enqueue_weekly_brief_cron(ctx: dict) -> dict:
    """Weekly scheduler. Fans out one ``send_weekly_brief`` per active brand owner.
    Never raises (a throwing cron would take the worker's cron loop down)."""
    settings = get_settings()
    if not settings.jobs_enabled:
        return {"status": "disabled", "enqueued": 0}
    # Don't fan out work that can't deliver: without SMTP every job would only
    # record a 'skipped' row. The channel being unconfigured is honest, not an error.
    if not smtp.smtp_configured(settings):
        return {"status": "skipped_no_smtp", "enqueued": 0}
    pool = ctx.get("redis")
    if pool is None:
        log.warning("weekly_brief.cron.no_pool")
        return {"status": "no_pool", "enqueued": 0}

    try:
        async with SessionLocal() as session:
            recipients = await _active_brief_recipients(session)
    except Exception as e:  # scan failure must not crash the cron loop
        log.warning("weekly_brief.cron.scan_failed", error=str(e)[:200])
        return {"status": "failed", "enqueued": 0}

    week = iso_week()
    enqueued = 0
    for brand_id, org_id, owner_id, _email in recipients:
        tenant = TenantContext(
            user_id=str(owner_id), user_uuid=owner_id, organization_id=org_id,
            brand_id=brand_id, member_id=_NIL_UUID, role_slugs=frozenset(), permissions=frozenset(),
        )
        try:
            await enqueue_tenant_job(
                pool, WEEKLY_BRIEF_JOB, tenant=tenant,
                _job_id=f"weekly_brief:{brand_id}:{owner_id}:{week}",  # arq-level weekly dedup
            )
            enqueued += 1
        except Exception as e:
            log.warning("weekly_brief.cron.enqueue_failed", error=str(e)[:200])
    log.info("weekly_brief.cron.enqueued", count=enqueued, week=week)
    return {"status": "ok", "enqueued": enqueued}


@tenant_job
async def send_weekly_brief(ctx: dict, session: AsyncSession, envelope: TenantEnvelope) -> dict:
    """Build + deliver ONE brand owner's weekly brief. The ``@tenant_job`` wrapper
    commits on return and rolls back + retries on exception, so a transient send
    (``NotificationRetryError``) is retried by ARQ; the dedup_key makes that safe."""
    settings = get_settings()
    tenant = TenantContext(
        user_id=envelope.user_uuid, user_uuid=envelope.user_id_uuid(),
        organization_id=envelope.org_uuid(), brand_id=envelope.brand_uuid(),
        member_id=_NIL_UUID, role_slugs=frozenset(), permissions=frozenset(),
    )
    if tenant.brand_id is None:
        return {"status": "no_brand"}

    user = await session.get(User, tenant.user_uuid)
    if user is None or not user.email:
        return {"status": "no_recipient"}

    row = await onboarding_service.get_profile_or_none(session, tenant.brand_id)
    if row is None:
        return {"status": "no_profile"}
    profile = BusinessProfileResponse.model_validate(row)

    plan = await build_weekly_plan(session, profile=profile, tenant=tenant)
    manage_url = f"{settings.public_base_url.rstrip('/')}/settings/notifications"
    subject, html = render_weekly_brief(plan, business_name=profile.business_name, manage_url=manage_url)

    delivery = await dispatch.deliver(
        session, settings, tenant=tenant, user_id=tenant.user_uuid, recipient_email=user.email,
        category="weekly_digest", channel="email", subject=subject, html=html,
        dedup_key=f"weekly_digest:email:{tenant.user_uuid}:{iso_week()}",
    )
    return {"status": delivery.status, "delivery_id": str(delivery.id)}
