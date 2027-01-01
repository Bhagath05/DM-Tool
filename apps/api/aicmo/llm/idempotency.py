"""Generation-scope context for provider idempotency + the durable ledger.

P0-4F.17A introduced a stable, deterministic idempotency key for provider calls
made inside a generation job. P0-4F.17C extends the same scope to carry the
tenant identity the durable ``provider_operations`` ledger needs, so the ledger
can be written at the provider-call boundary (the LLM router / image render)
without threading identity through every executor.

What the scope carries (bound by ``execute_job`` for one attempt):
  * ``job_id``          — the durable GenerationJob id (key material + ledger FK).
  * ``organization_id`` / ``brand_id`` — tenant identity for ledger rows + RLS.
  * ``user_uuid``       — for the RLS user GUC on the ledger's own sessions.
  * ``used_operations`` — guards against two calls of the SAME operation label
                          within one attempt (a programming error — each current
                          executor makes exactly one LLM call and ≤1 image render).

Key derivation (unchanged from 17A):
  ``provider_idempotency_key(op) = "dmtool-gen-" + sha256(f"{job_id}:{op}")``.
  Pure function of ``(job_id, operation)`` → stable across retries/restarts;
  different jobs/operations → different keys; carries no prompt/secret/tenant id.

A stable key is provider-level DUPLICATE-REQUEST protection, NOT a proof of
exactly-once external execution (OpenAI's contract is UNCONFIRMED — see
``docs/production/P0-4F.17B_PROVIDER_OPERATION_LEDGER_DESIGN.md``).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, field

# Namespaced so it is recognisable in a provider dashboard/log and can never
# collide with a client-supplied idempotency key.
_KEY_PREFIX = "dmtool-gen-"


@dataclass
class GenerationOpContext:
    """The active generation job's identity for the current attempt."""

    job_id: str
    organization_id: str | None = None
    brand_id: str | None = None
    user_uuid: str | None = None
    used_operations: set[str] = field(default_factory=set)


_CTX: contextvars.ContextVar[GenerationOpContext | None] = contextvars.ContextVar(
    "generation_op_context", default=None
)


@contextlib.contextmanager
def generation_operation_scope(
    job_id: str,
    *,
    organization_id: str | None = None,
    brand_id: str | None = None,
    user_uuid: str | None = None,
) -> Iterator[GenerationOpContext]:
    """Bind the generation job's identity for the duration of the executor run.

    The contextvar propagates across ``await`` within the same task and is ALWAYS
    reset on exit, so a long-lived worker never leaks one job's identity into the
    next job it runs.
    """
    ctx = GenerationOpContext(
        job_id=job_id,
        organization_id=organization_id,
        brand_id=brand_id,
        user_uuid=user_uuid,
    )
    token = _CTX.set(ctx)
    try:
        yield ctx
    finally:
        _CTX.reset(token)


@contextlib.contextmanager
def generation_idempotency_scope(job_id: str | None) -> Iterator[None]:
    """Back-compat (P0-4F.17A): bind only the job id (no tenant identity).

    Used by callers/tests that need the stable idempotency key but not the
    ledger. Prefer :func:`generation_operation_scope` from ``execute_job``.
    """
    ctx = GenerationOpContext(job_id=job_id) if job_id else None
    token = _CTX.set(ctx)
    try:
        yield
    finally:
        _CTX.reset(token)


def current_generation_context() -> GenerationOpContext | None:
    """The active generation scope's context, or ``None`` outside a job."""
    return _CTX.get()


def current_generation_job_id() -> str | None:
    """The job id bound by the active generation scope, if any (else ``None``)."""
    ctx = _CTX.get()
    return ctx.job_id if ctx else None


def provider_idempotency_key(operation: str) -> str | None:
    """Stable idempotency key for ``operation`` within the current generation
    job, or ``None`` when there is no active generation scope.

    ``operation`` is a short, static label identifying the logical provider
    operation within the job (e.g. ``"llm"``, ``"image"``, ``"image:0"``). It
    MUST be stable across retries and distinct for operations that must not share
    a provider response.
    """
    ctx = _CTX.get()
    if ctx is None or not ctx.job_id:
        return None
    digest = hashlib.sha256(f"{ctx.job_id}:{operation}".encode()).hexdigest()
    return f"{_KEY_PREFIX}{digest}"
