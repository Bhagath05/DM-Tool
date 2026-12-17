"""Registers visual generation as a generation-job executor (P0-2C).

Imported by the generation worker task so the worker can run ``kind="visual"``
jobs. The executor adds its writes to the caller's session and never commits —
the generation-job runner commits the visual + its renders + the metered charge
+ the job's completion atomically.

STRICT image policy: for image-based visual types the render is mandatory and a
failure fails the whole job (no partial visual/renders/usage_event). ``reel`` is
not an image type, so it completes with a brief and zero renders. This is
distinct from the ads best-effort path (P0-2B), which is not routed here.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.modules.generation.service import GenerationResult, register_executor

# The GeneratedVisual / RenderedVisual models are already registered in the
# worker via the ads executor; import them here too so this module is
# self-sufficient (the worker is the first place a visual is flushed).
from aicmo.modules.visuals import models as _visuals_models  # noqa: F401
from aicmo.modules.visuals import render_models as _render_models  # noqa: F401
from aicmo.modules.visuals import service as visuals_service
from aicmo.modules.visuals.schemas import GenerateVisualRequest
from aicmo.tenancy.context import TenantContext

VISUAL_JOB_KIND = "visual"


async def execute(
    session: AsyncSession, tenant: TenantContext, request_payload: dict
) -> GenerationResult:
    payload = GenerateVisualRequest.model_validate(request_payload)
    visual_id, render_status = await visuals_service.execute_visual_generation(
        session, tenant=tenant, payload=payload
    )
    return GenerationResult(content_id=visual_id, summary={"render": render_status})


register_executor(VISUAL_JOB_KIND, execute)
