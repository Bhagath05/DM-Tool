"""Arq worker settings.

Run with:  pnpm --filter @ai-cmo/api worker
Or:        uv run arq aicmo.queue.worker.WorkerSettings
"""

from __future__ import annotations

from arq import cron, func
from arq.connections import RedisSettings

from aicmo.config import get_settings, validate_worker_secrets

_settings = get_settings()
# Fail closed BEFORE arq registers/processes any job: in production a missing
# broker / DB / token-encryption / media-signing / default-LLM key would
# otherwise surface only when a job runs. No-op in dev/staging. Names-only
# errors — never secret values.
validate_worker_secrets(_settings)


def _redis_settings_from_url(url: str) -> RedisSettings:
    # arq expects a host/port object; build one from the URL.
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return RedisSettings(
        host=parsed.hostname or "localhost",
        port=parsed.port or 6379,
        database=int((parsed.path or "/0").lstrip("/") or 0),
        password=parsed.password,
    )


async def startup(ctx: dict) -> None:
    ctx["env"] = _settings.api_env
    # P0-4: the worker is a separate process from the API and must init Sentry
    # itself, or job exceptions would never reach Sentry. No-op without a DSN.
    try:
        from aicmo.observability.sentry import init_sentry

        init_sentry()
    except Exception:
        pass


async def shutdown(ctx: dict) -> None:
    pass


# Central job registry. Every feature module that adds a `tasks.py`
# appends its `@tenant_job`-decorated functions here so the worker
# discovers them. Phase 0 ships only the reference job.
from aicmo.auth.email_delivery import AUTH_EMAIL_JOB, AUTH_EMAIL_MAX_TRIES  # noqa: E402
from aicmo.auth.tasks import send_auth_email  # noqa: E402
from aicmo.modules.advisor.tasks import (  # noqa: E402
    enqueue_learning_cycle_cron,
    evaluate_advisor_outcomes,
)
from aicmo.modules.belief.tasks import form_brand_beliefs  # noqa: E402
from aicmo.modules.business_brain.tasks import (  # noqa: E402
    run_business_brain_research,
    run_business_brain_website_research,
)
from aicmo.modules.generation.service import GENERATION_JOB_TIMEOUT_SECONDS  # noqa: E402
from aicmo.modules.generation.tasks import run_generation_job  # noqa: E402
from aicmo.modules.integrations.tasks import collect_metrics_cron  # noqa: E402
from aicmo.modules.notifications.tasks import (  # noqa: E402
    WEEKLY_BRIEF_JOB,
    enqueue_weekly_brief_cron,
    send_weekly_brief,
)
from aicmo.modules.operations.tasks import operations_cycle_cron  # noqa: E402
from aicmo.modules.publishing.tasks import (  # noqa: E402
    publish_due_cron,
    publish_due_scheduled_posts,
)
from aicmo.modules.social.content_metrics import collect_content_metrics_cron  # noqa: E402
from aicmo.modules.video.tasks import generate_video_stub, render_design_video  # noqa: E402
from aicmo.observability.health import monitor_system_cron  # noqa: E402
from aicmo.queue.reference import echo_tenant_job  # noqa: E402

ALL_JOBS: list = [
    echo_tenant_job,
    # P0-2A — asynchronous LLM generation (content pilot; kind-dispatched).
    # Explicit, bounded policy: GENERATION_JOB_TIMEOUT_SECONDS per attempt, at
    # most 2 tries. Idempotent + crash-recoverable: the job runner's atomic claim
    # reclaims only jobs idle past this same timeout, so a retry never double-runs
    # a live attempt or double-charges. The timeout and the stale-reclaim bound
    # are the SAME constant so they can't drift.
    func(
        run_generation_job,
        name="run_generation_job",
        timeout=GENERATION_JOB_TIMEOUT_SECONDS,
        max_tries=2,
    ),
    generate_video_stub,
    render_design_video,
    evaluate_advisor_outcomes,
    form_brand_beliefs,
    publish_due_scheduled_posts,
    run_business_brain_research,
    run_business_brain_website_research,
    # System job (not tenant-scoped): resilient auth-email delivery with a
    # bounded retry budget for transient SMTP failures.
    func(send_auth_email, name=AUTH_EMAIL_JOB, max_tries=AUTH_EMAIL_MAX_TRIES),
    # P0-6A — proactive weekly AI Coach brief (tenant-scoped). Bounded retries for
    # transient SMTP failures; the dedup_key makes retries safe (never double-send).
    func(send_weekly_brief, name=WEEKLY_BRIEF_JOB, max_tries=4),
]

# P0-3 + P0-4: time-driven jobs. `run_at_startup=False`; arq fires them at the
# configured cron times. `second=0` → once per minute.
CRON_JOBS: list = [
    cron(publish_due_cron, second=0, run_at_startup=False),
    cron(monitor_system_cron, second=0, run_at_startup=False),
    # Phase 8 — the AI employee's daily shift. Once a day at the configured
    # hour; reuses run_operations_cycle (same function /operations/tick calls).
    # Guarded by an emergency stop + the existing master switches.
    cron(
        operations_cycle_cron,
        hour=_settings.operations_daily_cron_hour,
        minute=0,
        second=0,
        run_at_startup=False,
    ),
    # Phase 2 — automated marketing-metrics collection. Every 6 hours, syncs
    # ACTIVE integration connections due for a refresh via the existing
    # service.sync (failure-isolated, idempotent, incremental).
    cron(
        collect_metrics_cron,
        hour={0, 6, 12, 18},
        minute=0,
        second=0,
        run_at_startup=False,
    ),
    # Phase 5 — per-content metrics collection for FB/YouTube/LinkedIn/Pinterest.
    # Every 12h (offset from the account-level cron); reads published posts and
    # writes SocialAsset + PerformanceSignal (failure-isolated, idempotent).
    cron(
        collect_content_metrics_cron,
        hour={3, 15},
        minute=0,
        second=0,
        run_at_startup=False,
    ),
    # Phase 7.5 follow-up — the learning-loop scheduler. Once a day it fans out
    # one evaluate_advisor_outcomes per active brand (evaluate due outcomes →
    # form eligible beliefs → reconcile), so the measured-outcome→belief loop
    # runs automatically. Reuses the existing registered job + enqueue path;
    # respects the jobs_enabled kill switch; daily _job_id dedup keeps it
    # idempotent. Offset from the other crons to spread load.
    cron(
        enqueue_learning_cycle_cron,
        hour=2,
        minute=30,
        second=0,
        run_at_startup=False,
    ),
    # P0-6A — proactive weekly AI Coach brief. Monday 08:00; fans out one brief
    # per active brand owner (verified email), gated by SMTP config + each user's
    # weekly_digest/email preference (pause/resume). Weekly _job_id dedup +
    # delivery dedup_key together guarantee at-most-once delivery per user/week.
    cron(
        enqueue_weekly_brief_cron,
        weekday="mon",
        hour=8,
        minute=0,
        second=0,
        run_at_startup=False,
    ),
]


class WorkerSettings:
    """Arq worker entrypoint. Job functions live in `ALL_JOBS`, populated
    by feature modules' `tasks.py` (see modules/<name>/tasks.py and the
    reference template in queue/reference.py). Time-driven jobs live in
    `CRON_JOBS`."""

    redis_settings = _redis_settings_from_url(_settings.redis_url)
    on_startup = startup
    on_shutdown = shutdown
    functions = ALL_JOBS
    cron_jobs = CRON_JOBS
    # P0-5: write the `arq:health-check` heartbeat key every 30s so the API's
    # /readyz queue-validation can detect a live worker.
    health_check_interval = 30
