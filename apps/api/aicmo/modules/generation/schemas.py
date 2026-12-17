"""Pydantic schemas for generation jobs."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from aicmo.modules.advisor.creative_recommendation_schemas import CreativeRecommendationView

GenerationJobStatus = Literal["queued", "running", "completed", "failed"]


class GenerationJobResponse(BaseModel):
    """Tenant-scoped job status. The client submits, polls this, and on
    ``completed`` fetches the asset via its existing resource endpoint
    (e.g. GET /api/v1/content/{result_content_id})."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    status: GenerationJobStatus
    # The produced asset id once completed (None until then). The client fetches
    # the full asset through the existing resource endpoint.
    result_content_id: uuid.UUID | None = None
    # Small, non-sensitive summary of the result — e.g. for ads the best-effort
    # image-render outcome: {"image_render": {"state": "rendered"|
    # "quota_exhausted"|"provider_failed"|"not_rendered", "detail": "..."}}.
    result_summary: dict | None = None
    # Failure is surfaced by category + a safe message (never secrets).
    error_category: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # P0-5C.3 — optional embedded recommendation snapshot (nullable, additive).
    # Old clients ignore it; the dedicated GET /jobs/{id}/recommendation is the
    # authoritative source of truth. Populated only by the single-job read.
    recommendation: CreativeRecommendationView | None = None
