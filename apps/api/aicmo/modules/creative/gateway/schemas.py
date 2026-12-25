from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from aicmo.modules.creative.gateway.selection import MAX_MODELS_PER_REQUEST

ModelId = Annotated[str, Field(min_length=1, max_length=100)]


class ModelView(BaseModel):
    model_id: str
    provider: str
    task: str
    display_name: str
    output_kind: str
    available: bool
    verified: bool
    aspect_ratios: list[str]
    resolutions: list[str]
    cost_cents: int | None
    cost_unit: str | None
    unavailable_reason: str | None


class GenerateRequest(BaseModel):
    mode: Literal["auto", "manual", "compare"]
    task: Literal["image.generate"] = "image.generate"
    prompt: str = Field(min_length=1, max_length=4000)
    # CS-4.3.1 — each listed model is a paid provider call: omit the list, or name
    # between 1 and MAX_MODELS_PER_REQUEST models. Longer lists (including
    # duplicates) are rejected, never truncated.
    model_ids: list[ModelId] | None = Field(
        default=None, min_length=1, max_length=MAX_MODELS_PER_REQUEST
    )
    aspect_ratio: str | None = "1:1"
    resolution: str | None = "standard"


class ModelResult(BaseModel):
    model_id: str
    provider: str
    # running | pending (generated, not yet saved) | succeeded | failed |
    # unknown (the provider may have generated + billed; never auto-retried).
    status: str
    # CS-4.1a internal lifecycle, exposed so provider success, storage and
    # accounting are separately observable. None on rows written before CS-4.1a.
    phase: str | None = None
    accounting: str | None = None
    error: str | None = None
    duration_ms: int | None = None
    cost_cents: int | None = None
    cost_unit: str | None = None
    usage_tokens: int | None = None
    width: int | None = None
    height: int | None = None
    mime_type: str | None = None
    storage_backend: str | None = None
    storage_key: str | None = None
    # Short-lived signed URL for a succeeded result, computed at read time from
    # the stored (backend, key). None when the result failed or signing is
    # unavailable. The raw key is never a public URL; this is the only access path.
    image_url: str | None = None


class JobResponse(BaseModel):
    id: uuid.UUID
    mode: str
    task: str
    status: str
    explanation: str | None
    results: list[ModelResult]
    error_message: str | None
    created_at: datetime | None = None


class GenerationSubmitResponse(JobResponse):
    """`POST /generations` only. ``replayed`` says what THIS request did — True when an
    idempotency key matched an existing job, which is returned unchanged and is never
    re-run; False when this request created the job (always False without a key).
    It is not a property of the job, so `GET` / history keep `JobResponse`."""

    replayed: bool


class GatewayErrorResponse(BaseModel):
    """Idempotency errors: ``detail`` is a plain, user-safe sentence; ``code`` is
    machine-readable (`idempotency_key_mismatch`, `idempotency_key_invalid`,
    `idempotency_key_reused`). Other gateway errors keep the plain `{detail}` shape."""

    detail: str
    code: str


class JobList(BaseModel):
    items: list[JobResponse]
