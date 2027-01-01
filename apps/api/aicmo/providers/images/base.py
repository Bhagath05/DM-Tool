"""ImageProvider abstract base.

A provider takes a self-contained `ImageRenderRequest` (prompt + size +
nothing-else-needed) and returns the raw bytes of the rendered PNG/JPG
plus minimal metadata. Storage, signing, persistence — all caller's
responsibility. The provider just renders.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal


AspectRatio = Literal["1:1", "4:5", "9:16", "16:9", "1.91:1"]


@dataclass
class ImageRenderRequest:
    """Everything a provider needs to produce one image.

    `prompt` should be the FINAL natural-language prompt — providers don't
    transform it. The caller (render service) is responsible for composing
    a good prompt from the brief.
    """

    prompt: str
    aspect_ratio: AspectRatio = "1:1"
    # Higher = better quality + more cost. Providers map this to their
    # own quality knob (e.g. OpenAI's `quality` field).
    quality: Literal["standard", "hd"] = "standard"
    # Optional negative prompt / things-to-avoid. Some providers ignore.
    negative_prompt: str | None = None
    # Retry budget for the provider SDK's OWN hidden retries. None keeps the
    # SDK default. Callers that own an explicit, conservative retry policy (the
    # CS-1 gateway) pass 0 so every physical provider request is decided — and
    # idempotency-keyed — by that policy, never silently re-sent by the SDK.
    provider_max_retries: int | None = None


class ImageResultUnusableError(RuntimeError):
    """The provider ACCEPTED the request and returned a response (so it may have
    billed), but the result cannot be used (no image data / undecodable bytes).

    Distinct from a rejection: callers must record any usage carried here and must
    not treat this as a free, retryable failure."""

    def __init__(self, message: str, *, usage_tokens: int | None = None) -> None:
        super().__init__(message)
        self.usage_tokens = usage_tokens


@dataclass
class ImageRenderResult:
    """What a provider returns to the render service.

    The bytes ARE the image file — caller writes them to disk and serves
    them via a signed URL. We never trust the provider's temporary URL
    long-term (OpenAI's expire in ~60min).
    """

    image_bytes: bytes
    mime_type: str  # e.g. "image/png"
    width: int
    height: int
    # Provider-side identifier of the generation, if any. Lets us audit/refund.
    provider_image_id: str | None
    # USD cents the provider call cost. None when the price cannot be derived from
    # trusted data (e.g. a token-priced model whose per-token rate is not
    # configured) — we never fabricate a cost. Callers treat None as "unknown".
    cost_cents: int | None
    # Round-trip latency in milliseconds. Useful for ops.
    latency_ms: int
    # Provider name for the storage row.
    provider_name: str
    # Real token usage reported inline by the provider (trusted usage data for
    # token-priced models, e.g. gpt-image-2.x). None when the provider returns none.
    usage_tokens: int | None = None
    # The provider's own request id for this call (e.g. OpenAI's x-request-id), when
    # exposed. Lets operators reconcile a generation with the provider's records.
    provider_request_id: str | None = None


class ImageProvider(ABC):
    """Implementations live in `aicmo/providers/images/<vendor>.py`."""

    #: Stable identifier used by the registry + persisted on RenderedVisual.
    name: str

    @abstractmethod
    async def render(self, request: ImageRenderRequest) -> ImageRenderResult: ...
