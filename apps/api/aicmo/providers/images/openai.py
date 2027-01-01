"""OpenAI Images provider.

Uses `gpt-image-2.6-sunburst` (current generation; `gpt-image-1` was shut down
by OpenAI on 2026-10-23). GPT-image models always return base64-encoded images
on `POST /v1/images/generations` — no extra HTTP fetch, and `response_format`
is unsupported. `quality` accepts low|medium|high (we use medium/high); `size`
accepts the standard enum values we map below.

Cost: gpt-image-2.x is TOKEN-priced and reports a real `usage` object inline.
The official per-token price is not published in the Images API reference, so we
do NOT fabricate a flat dollar cost — `cost_cents` is None (unknown) and we
surface the trusted `usage_tokens` instead. Wire a per-token rate here when it
is published to turn tokens into cents.
"""

from __future__ import annotations

import base64
import binascii
import time

import structlog
from openai import AsyncOpenAI

from aicmo.config import get_settings
from aicmo.llm.idempotency import provider_idempotency_key
from aicmo.providers.images.base import (
    AspectRatio,
    ImageProvider,
    ImageRenderRequest,
    ImageRenderResult,
    ImageResultUnusableError,
)

log = structlog.get_logger()


# GPT-image quality knob: low | medium | high are supported for GPT-image
# models (xhigh/max are gpt-image-2.5-only; standard/hd are legacy). We expose
# our own internal `standard | hd` so callers don't depend on provider
# terminology; the mapping below survives a provider swap.
_MODEL = "gpt-image-2.6-sunburst"

_QUALITY_FOR_PROVIDER: dict[str, str] = {
    "standard": "medium",
    "hd": "high",
}

# OpenAI Images currently accepts these explicit sizes only. We map our
# AspectRatio enum to the closest supported size.
_SIZE_FOR_ASPECT: dict[AspectRatio, str] = {
    "1:1": "1024x1024",
    "4:5": "1024x1536",   # OpenAI's portrait
    "9:16": "1024x1536",  # OpenAI doesn't ship true 9:16 — closest portrait
    "16:9": "1536x1024",  # OpenAI's landscape
    "1.91:1": "1536x1024",
}


def _dims(size: str) -> tuple[int, int]:
    w, h = size.split("x")
    return int(w), int(h)


class OpenAIImageProvider(ImageProvider):
    name = "openai"

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.openai_api_key or settings.openai_api_key.endswith(
            "replace_me"
        ):
            raise RuntimeError(
                "OPENAI_API_KEY is not set — image rendering is unavailable."
            )
        self._client = AsyncOpenAI(api_key=settings.openai_api_key)

    async def render(self, request: ImageRenderRequest) -> ImageRenderResult:
        size = _SIZE_FOR_ASPECT.get(request.aspect_ratio, "1024x1024")
        internal_quality = "hd" if request.quality == "hd" else "standard"
        provider_quality = _QUALITY_FOR_PROVIDER[internal_quality]

        prompt = request.prompt
        if request.negative_prompt:
            prompt = (
                f"{prompt}\n\n"
                f"Strictly avoid: {request.negative_prompt}"
            )

        # P0-4F.17A: inside a generation scope, send an `Idempotency-Key` header
        # with a key STABLE across retries/restarts (derived from the durable job
        # id + the "image" operation). OpenAI does NOT officially document
        # idempotency for the Images endpoint (P0-4F.17B / CS-4.1a: UNCONFIRMED),
        # so the header MAY dedup but carries NO guarantee — correctness must not
        # rely on it. Outside a scope the key is None and the header is omitted.
        idempotency_key = provider_idempotency_key("image")
        extra_headers: dict[str, str] | None = None
        if idempotency_key:
            extra_headers = {"Idempotency-Key": idempotency_key}
        # The SDK silently re-sends timed-out / 408 / 409 / 429 / 5xx requests by
        # default. A caller with its own conservative retry policy passes 0 so no
        # physical request is re-sent behind its back.
        client = self._client
        if request.provider_max_retries is not None:
            client = client.with_options(max_retries=request.provider_max_retries)
        started = time.monotonic()
        # GPT-image models always return base64; `response_format` is unsupported.
        resp = await client.images.generate(
            model=_MODEL,
            prompt=prompt,
            size=size,  # type: ignore[arg-type]
            quality=provider_quality,  # type: ignore[arg-type]
            n=1,
            extra_headers=extra_headers,
        )
        latency_ms = int((time.monotonic() - started) * 1000)

        # Trusted usage straight from the provider response (token-priced models).
        # Read BEFORE validating the payload so an unusable-but-billed response
        # still reports its usage.
        usage = getattr(resp, "usage", None)
        usage_tokens = getattr(usage, "total_tokens", None) if usage is not None else None
        provider_request_id = getattr(resp, "_request_id", None)

        if not resp.data or not resp.data[0].b64_json:
            raise ImageResultUnusableError(
                "OpenAI Images returned no image data — check API quota / content filters.",
                usage_tokens=usage_tokens,
            )
        try:
            image_bytes = base64.b64decode(resp.data[0].b64_json)
        except (binascii.Error, ValueError) as exc:
            raise ImageResultUnusableError(
                "OpenAI Images returned undecodable image data.",
                usage_tokens=usage_tokens,
            ) from exc
        width, height = _dims(size)

        log.info(
            "image_render.completed",
            provider="openai",
            model=_MODEL,
            size=size,
            quality=provider_quality,
            latency_ms=latency_ms,
            bytes=len(image_bytes),
            usage_tokens=usage_tokens,
        )

        return ImageRenderResult(
            image_bytes=image_bytes,
            mime_type="image/png",
            width=width,
            height=height,
            provider_image_id=None,  # GPT-image models don't return a stable id
            # Token-priced model, no configured per-token rate → cost is unknown
            # (we never fabricate one); the trusted token usage is surfaced instead.
            cost_cents=None,
            latency_ms=latency_ms,
            provider_name=self.name,
            usage_tokens=usage_tokens,
            provider_request_id=provider_request_id,
        )
