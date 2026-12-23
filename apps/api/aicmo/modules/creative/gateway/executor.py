"""Server-side generation with an explicit, conservative provider-retry policy.

Credentials stay in the existing image adapter. One call to
:func:`generate_image` is ONE logical provider operation: every physical request
it sends carries the same idempotency key (bound by the caller's
``generation_idempotency_scope``), and the provider SDK's own hidden retries are
disabled (``provider_max_retries=0``) so this module decides every re-send.

CS-4.1a retry policy — OpenAI does not document idempotency for the Images
endpoint, so a re-sent request may be a second PAID generation:

* re-send ONLY when the request provably never reached the provider (the
  connection could not be established) or the provider explicitly refused it
  without processing it (HTTP 429). Bounded, jittered backoff, same key;
* NEVER re-send an ambiguous outcome (our own deadline, connection lost after
  send, 5xx, 408/409) — raise :class:`GenerationOutcomeUnknownError`;
* a definitive rejection (other 4xx, refusal) raises :class:`GenerationRejectedError`;
* a provider response that cannot be used (no/undecodable image data) raises
  :class:`GenerationResultUnusableError`, carrying any usage the provider reported.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass

import httpx
import structlog

from aicmo.modules.creative.design.image_providers import ImageGenRequest, OpenAIImageGenProvider
from aicmo.modules.creative.gateway.registry import ModelCapability
from aicmo.modules.generation.provider_ops import ProviderPreSubmissionError, classify_failure
from aicmo.providers.images.base import ImageResultUnusableError

log = structlog.get_logger()

_TIMEOUT_S = 45.0
# Physical requests per logical operation. Only provably-unprocessed failures
# (never sent / 429) can consume more than one.
_MAX_ATTEMPTS = 3
_BACKOFF_BASE_S = 1.0
_BACKOFF_CAP_S = 8.0

# The connection was never established, so no request bytes reached the provider.
_NEVER_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    ProviderPreSubmissionError,
)

OUTCOME_FAILED = "failed"
OUTCOME_UNKNOWN = "unknown"
OUTCOME_UNUSABLE = "unusable"


class GenerationError(RuntimeError):
    """A generation that did not yield a usable image. ``outcome`` says what is
    known about the provider side: ``failed`` (definitively not generated),
    ``unknown`` (may have generated + billed), ``unusable`` (responded, unusable)."""

    outcome = OUTCOME_FAILED

    def __init__(
        self,
        message: str,
        *,
        code: str = "error",
        provider_attempts: int = 0,
        usage_tokens: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.provider_attempts = provider_attempts
        self.usage_tokens = usage_tokens


class GenerationRejectedError(GenerationError):
    outcome = OUTCOME_FAILED


class GenerationOutcomeUnknownError(GenerationError):
    outcome = OUTCOME_UNKNOWN


class GenerationResultUnusableError(GenerationError):
    outcome = OUTCOME_UNUSABLE


@dataclass(frozen=True)
class GenerationOutput:
    image_bytes: bytes
    mime: str
    width: int | None
    height: int | None
    cost_cents: int | None
    duration_ms: int
    model: str
    provider: str
    usage_tokens: int | None = None
    provider_request_id: str | None = None
    provider_attempts: int = 1


def _safe_error(exc: BaseException) -> str:
    text = str(exc).replace("\n", " ")
    for secret in ("sk-", "api_key", "Bearer "):
        if secret.lower() in text.lower():
            return "The image provider rejected the request."
    return text[:240] or "The image provider failed."


def _never_sent(exc: BaseException) -> bool:
    # Follows only EXPLICIT causes (`raise X from err`, which is how the OpenAI SDK
    # wraps httpx errors) — never the implicit __context__, which can carry an
    # unrelated earlier exception and must not make an ambiguous failure look safe.
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, _NEVER_SENT):
            return True
        seen.add(id(cur))
        cur = cur.__cause__
    return False


def classify_provider_failure(exc: BaseException) -> tuple[str, str]:
    """``(category, code)`` with category ``retry | unknown | failed | unusable``.

    Reuses the P0-4F.17D classifier and only refines it where this path knows
    more: our own deadline is ambiguous (the request was in flight), and a
    connection that was never established is provably not submitted."""
    if isinstance(exc, ImageResultUnusableError):
        return OUTCOME_UNUSABLE, "result_unusable"
    if isinstance(exc, TimeoutError):
        return OUTCOME_UNKNOWN, "local_deadline"
    if _never_sent(exc):
        return "retry", "not_submitted"
    if getattr(exc, "code", None) == "insufficient_quota":
        return OUTCOME_FAILED, "insufficient_quota"
    return classify_failure(exc)


def _backoff_s(attempt: int) -> float:
    ceiling = min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * (2 ** (attempt - 1)))
    return ceiling / 2 + random.uniform(0, ceiling / 2)


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


_UNKNOWN_DEADLINE = (
    "The image provider timed out before confirming the result. It may still have "
    "generated (and billed) the image, so DM Tool did not retry automatically."
)
_UNKNOWN_TRANSPORT = (
    "The connection to the image provider failed before the result was confirmed. "
    "It may still have generated (and billed) the image, so DM Tool did not retry automatically."
)
_UNUSABLE = "The image provider responded but returned no usable image."
_BUSY = "The image provider is busy right now. Nothing was generated — try again in a minute."
_UNREACHABLE = "Could not reach the image provider. Nothing was sent — try again in a minute."


def _outcome_error(category: str, code: str, exc: BaseException, attempts: int) -> GenerationError:
    if category == OUTCOME_UNUSABLE:
        return GenerationResultUnusableError(
            _UNUSABLE,
            code=code,
            provider_attempts=attempts,
            usage_tokens=getattr(exc, "usage_tokens", None),
        )
    if category == OUTCOME_UNKNOWN:
        message = _UNKNOWN_DEADLINE if code == "local_deadline" else _UNKNOWN_TRANSPORT
        return GenerationOutcomeUnknownError(message, code=code, provider_attempts=attempts)
    if category == "retry":  # retry budget exhausted: still provably unprocessed
        message = _UNREACHABLE if code == "not_submitted" else _BUSY
        return GenerationRejectedError(message, code=code, provider_attempts=attempts)
    return GenerationRejectedError(_safe_error(exc), code=code, provider_attempts=attempts)


async def generate_image(
    model: ModelCapability,
    *,
    prompt: str,
    aspect_ratio: str,
    resolution: str | None,
) -> GenerationOutput:
    del resolution
    if model.provider != "openai" or model.model_id != "gpt-image-2.6-sunburst":
        raise GenerationRejectedError(
            "No server-side executor is registered for that model.", code="no_executor"
        )
    provider = OpenAIImageGenProvider()
    request = ImageGenRequest(prompt=prompt, aspect=aspect_ratio, provider_max_retries=0)
    attempts = 0
    while True:
        attempts += 1
        log.info("gateway.provider_call.initiated", model=model.model_id, attempt=attempts)
        try:
            result = await asyncio.wait_for(provider.generate(request), timeout=_TIMEOUT_S)
        except Exception as exc:
            category, code = classify_provider_failure(exc)
            if category == "retry" and attempts < _MAX_ATTEMPTS:
                log.warning(
                    "gateway.provider_call.retrying",
                    model=model.model_id,
                    attempt=attempts,
                    code=code,
                )
                await _sleep(_backoff_s(attempts))
                continue
            error = _outcome_error(category, code, exc, attempts)
            event = {
                OUTCOME_UNKNOWN: "gateway.provider_call.outcome_unknown",
                OUTCOME_UNUSABLE: "gateway.provider_call.result_unusable",
            }.get(error.outcome, "gateway.provider_call.rejected")
            log.warning(
                event,
                model=model.model_id,
                attempts=attempts,
                code=code,
                error_type=type(exc).__name__,
            )
            raise error from None
        log.info(
            "gateway.provider_call.succeeded",
            model=model.model_id,
            attempts=attempts,
            usage_tokens=getattr(result, "usage_tokens", None),
        )
        return GenerationOutput(
            image_bytes=result.image_bytes,
            mime=result.mime,
            width=result.width,
            height=result.height,
            cost_cents=result.cost_cents,
            duration_ms=result.duration_ms,
            model=result.model or model.model_id,
            provider=result.provider or model.provider,
            usage_tokens=getattr(result, "usage_tokens", None),
            provider_request_id=getattr(result, "provider_request_id", None),
            provider_attempts=attempts,
        )
