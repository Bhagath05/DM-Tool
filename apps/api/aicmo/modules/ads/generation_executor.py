"""Registers ad generation as a generation-job executor (P0-2B).

Imported by the generation worker task so the worker can run ``kind="ad"`` jobs.
The executor adds its writes to the caller's session and never commits — the
generation-job runner commits the ad + its metered charge + the job's completion
atomically. Image rendering is best-effort (isolated in a SAVEPOINT in the
service); the structured image-render status rides in the job's result_summary.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.modules.ads import service as ads_service
from aicmo.modules.ads.schemas import GenerateAdRequest
from aicmo.modules.generation.service import GenerationResult, register_executor

# Register the ORM models the worker flushes for an ad's companion image (the
# worker is the first place an ad writes these). Same class of fix as the
# content executor's ops_models import.
from aicmo.modules.visuals import models as _visuals_models  # noqa: F401
from aicmo.modules.visuals import render_models as _render_models  # noqa: F401
from aicmo.tenancy.context import TenantContext

AD_JOB_KIND = "ad"


async def execute(
    session: AsyncSession, tenant: TenantContext, request_payload: dict
) -> GenerationResult:
    payload = GenerateAdRequest.model_validate(request_payload)
    ad_id, image_status = await ads_service.execute_ad_generation(
        session, tenant=tenant, payload=payload
    )
    # The image-render outcome (rendered / quota_exhausted / provider_failed) is
    # surfaced to the client via the job's result_summary — never swallowed.
    return GenerationResult(content_id=ad_id, summary={"image_render": image_status})


register_executor(AD_JOB_KIND, execute)
