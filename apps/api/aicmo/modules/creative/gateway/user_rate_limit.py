"""CS-4.3.1 — per-user rate limit for NEW Creative Gateway generations.

Reuses the platform's PostgreSQL fixed-window limiter (``security.rate_limit.consume``)
— the same mechanism as the per-IP middleware — so the limit holds across API
processes. Unlike the middleware (which fails OPEN), this paid-path check fails
CLOSED: if the limiter cannot be consulted, no generation starts.

The bucket is keyed on the authenticated user's UUID alone (server-side identity
from ``require_tenant``; never a header), across all of the user's organizations,
so neither IP rotation nor extra workspaces multiply the allowance. The key holds
no tenant data and counts are never exposed.
"""

from __future__ import annotations

import uuid

import structlog
from fastapi import HTTPException

from aicmo.config import get_settings
from aicmo.db.session import SessionLocal
from aicmo.security import rate_limit

log = structlog.get_logger()

SCOPE = "gen_user"


class UserRateLimitedError(RuntimeError):
    """This user started too many new generations in the current window."""


class RateLimiterUnavailableError(RuntimeError):
    """The limiter could not be consulted; the request must not proceed."""


def bucket_key(user_uuid: uuid.UUID) -> str:
    return f"gw:{SCOPE}:{user_uuid}"


async def enforce_user_generation_rate(user_uuid: uuid.UUID) -> None:
    """Consume one unit of the user's per-minute generation allowance.

    Raises :class:`UserRateLimitedError` when over the limit and
    :class:`RateLimiterUnavailableError` on any other failure (fail closed). Uses
    its own session, so it never commits or rolls back the caller's transaction.
    """
    limit = get_settings().gateway_user_generation_rate_limit
    try:
        async with SessionLocal() as session:
            await rate_limit.consume(session, key=bucket_key(user_uuid), limit=limit)
    except HTTPException as exc:
        if exc.status_code == 429:
            log.info("gateway.rate_limit.user_exceeded", limit=limit)
            raise UserRateLimitedError("Too many requests. Try again in a minute.") from None
        log.warning("gateway.rate_limit.unavailable", error_type=type(exc).__name__)
        raise RateLimiterUnavailableError() from None
    except Exception as exc:
        log.warning("gateway.rate_limit.unavailable", error_type=type(exc).__name__)
        raise RateLimiterUnavailableError() from None
