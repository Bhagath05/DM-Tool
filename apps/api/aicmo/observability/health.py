"""Deep health checks (P0-5) + the system-monitor cron (P0-4 DB/Redis alerts).

`readiness()` validates the three runtime dependencies — PostgreSQL, Redis,
and the job queue — and is what the `/readyz` endpoint and the monitor cron
both call. The shallow `/health` (liveness) stays as-is.
"""

from __future__ import annotations

import time

import structlog

log = structlog.get_logger()


async def check_db() -> dict:
    """PostgreSQL: a real round-trip (`SELECT 1`)."""
    from sqlalchemy import text  # noqa: PLC0415

    from aicmo.db.session import SessionLocal  # noqa: PLC0415

    t0 = time.monotonic()
    try:
        async with SessionLocal() as session:
            await session.execute(text("SELECT 1"))
        return {"ok": True, "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}


async def _redis_client():
    import redis.asyncio as redis  # noqa: PLC0415

    from aicmo.config import get_settings  # noqa: PLC0415

    return redis.from_url(get_settings().redis_url)


async def check_redis() -> dict:
    """Redis: a real PING."""
    t0 = time.monotonic()
    client = None
    try:
        client = await _redis_client()
        await client.ping()
        return {"ok": True, "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass


async def check_queue() -> dict:
    """Job queue: look for the Arq worker heartbeat key. The worker writes
    `<queue_name>:health-check` every `health_check_interval`; its absence
    means no worker is consuming jobs. The key is derived from arq's own
    constants so it can never drift from what the worker actually writes
    (the worker uses arq's default queue name)."""
    from arq.constants import default_queue_name, health_check_key_suffix

    client = None
    try:
        client = await _redis_client()
        val = await client.get(default_queue_name + health_check_key_suffix)
        return {
            "ok": val is not None,
            "detail": "worker heartbeat present" if val else "no recent worker heartbeat",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass


async def readiness() -> tuple[bool, dict]:
    """Return (overall_ok, per-dependency report).

    `overall_ok` requires DB + Redis (the API's hard dependencies). The queue
    heartbeat is reported but does NOT fail API readiness — the API can serve
    requests while the worker is restarting; a missing worker is surfaced
    separately by the monitor + the `queue` field."""
    db = await check_db()
    rd = await check_redis()
    q = await check_queue()
    overall = bool(db["ok"] and rd["ok"])
    return overall, {"database": db, "redis": rd, "queue": q}


async def monitor_system_cron(ctx: dict) -> dict:
    """Every-minute cron: alert on DB/Redis/worker-queue failure (P0-4) and on
    slow queries surfaced by pg_stat_statements (P1)."""
    from aicmo.observability.alerts import alert  # noqa: PLC0415

    ok, report = await readiness()
    degraded = [k for k, v in report.items() if isinstance(v, dict) and not v.get("ok")]
    if degraded:
        await alert(
            f"Health check degraded: {', '.join(degraded)}",
            level="error" if not ok else "warning",
            report=report,
        )

    # P1 — slow-query scan. Best-effort: degrades silently if the extension
    # isn't installed, and never fails the health report.
    slow = await _scan_slow_queries()
    report["slow_queries"] = slow
    if slow.get("breached"):
        worst = slow["breached"][0]
        await alert(
            f"{len(slow['breached'])} slow queries (slowest mean "
            f"{worst['mean_ms']}ms over {worst['calls']} calls)",
            level="warning",
            slow_queries=slow["breached"],
        )

    # P0-2A.1 — reclaim/fail abandoned async generation jobs (worker-death
    # recovery). Reuses this existing every-minute cron. Best-effort: a sweep
    # failure must never break the health report. Status-only + atomic, so it
    # cannot create content or billing (see service.sweep_abandoned_jobs).
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.generation.service import sweep_abandoned_jobs

        async with SessionLocal() as _s:
            report["generation_abandoned_swept"] = await sweep_abandoned_jobs(_s)
    except Exception as e:  # maintenance sweep never fails the health report
        log.warning("generation.sweep_failed", error=str(e)[:200])

    # P0-2E — record-level backstop: reconcile strategy records left 'pending'
    # whose generation job reached a terminal 'failed' state (timeout/worker
    # death/stale sweep). Runs after the job sweep. Status-only + best-effort;
    # never runs an LLM or touches billing.
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.strategist.service import reconcile_abandoned_strategies

        async with SessionLocal() as _s:
            report["strategy_records_reconciled"] = await reconcile_abandoned_strategies(_s)
    except Exception as e:  # reconciliation never fails the health report
        log.warning("strategist.reconcile_failed", error=str(e)[:200])

    # P0-4F.17C — provider-operation ledger recovery: sweep SUBMITTED operations
    # abandoned past the stale bound → UNKNOWN (status-only, per authorized tenant
    # context, NEVER a recall). Best-effort; never fails the health report.
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.generation.provider_ops import (
            sweep_stale_provider_operations,
        )

        async with SessionLocal() as _s:
            report["provider_ops_swept_unknown"] = await sweep_stale_provider_operations(_s)
    except Exception as e:  # maintenance sweep never fails the health report
        log.warning("provider_ops.sweep_failed", error=str(e)[:200])

    # CS-4.1a — creative-gateway recovery: settle abandoned in-flight operations
    # (status only) and retry due storage/accounting from durably captured
    # results. Bounded batch, per-org authorized context, NEVER calls the image
    # provider. Best-effort; never fails the health report.
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.creative.gateway.service import sweep_recoverable_jobs

        async with SessionLocal() as _s:
            report["gateway_recovery"] = await sweep_recoverable_jobs(_s)
    except Exception as e:  # recovery sweep never fails the health report
        log.warning("gateway.recovery.sweep_failed", error_type=type(e).__name__)

    # P0-4F.17E.1 — queue recovery (F-1): re-dispatch generation jobs stuck QUEUED
    # with no live queue message (crash / lost Redis message). Uses this cron's own
    # ARQ pool; bounded, per-org authorized context, idempotent (_job_id dedup +
    # atomic claim). Best-effort; gracefully skips when the pool is unavailable.
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.generation.service import recover_orphaned_queued_jobs

        pool = ctx.get("redis")
        if pool is not None:
            async with SessionLocal() as _s:
                report["queue_recovery"] = await recover_orphaned_queued_jobs(_s, pool=pool)
    except Exception as e:  # recovery sweep never fails the health report
        log.warning("generation.queue_recovery_failed", error=str(e)[:200])

    # P0-4F.17E.3 — quota-reservation reconciliation (F-4): settle/release/retain
    # reservations whose job reached a terminal state (backstop to the inline
    # settle; conservative for ambiguous provider outcomes). Bounded, per-org
    # authorized context, idempotent. Best-effort; never fails the health report.
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.billing.reservation import reconcile_reservations

        async with SessionLocal() as _s:
            report["quota_reservations_reconciled"] = await reconcile_reservations(_s)
    except Exception as e:  # reconciliation sweep never fails the health report
        log.warning("billing.quota_reconcile_failed", error=str(e)[:200])

    # CS-4.3.3 — backstop for Creative Gateway reservations (runs after the gateway
    # recovery sweep above has moved stale rows to a definitive phase). Never calls
    # a provider; never releases a retained reservation. Best-effort.
    try:
        from aicmo.db.session import SessionLocal
        from aicmo.modules.billing.reservation import reconcile_creative_reservations

        async with SessionLocal() as _s:
            report["creative_reservations_reconciled"] = await reconcile_creative_reservations(_s)
    except Exception as e:  # never fails the health report
        log.warning("billing.creative_reconcile_failed", error_type=type(e).__name__)

    return report


async def _scan_slow_queries() -> dict:
    """Read the slow-query threshold from settings and scan pg_stat_statements."""
    from aicmo.config import get_settings  # noqa: PLC0415
    from aicmo.observability.slow_queries import top_slow_queries  # noqa: PLC0415

    settings = get_settings()
    return await top_slow_queries(
        threshold_ms=settings.slow_query_alert_ms,
        limit=settings.slow_query_top_n,
    )
