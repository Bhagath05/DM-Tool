"""Registers campaign-plan generation as a generation-job executor (P0-2D).

Imported by the generation worker task so the worker can run ``kind="campaign"``
jobs. The executor adds its writes to the caller's session and never commits —
the generation-job runner commits the campaign plan + its AI-audit row + its
metered charge + the job's completion atomically.

A campaign plan is a single LLM call that persists ONE ``CampaignPlan`` row (a
plan of day-briefs). It does NOT fan out to content/ads/visuals generation, so
there are no child jobs and no partial-campaign risk. A day-count mismatch is
surfaced by the service as a terminal error (see ``CampaignPlanIncompleteError``)
so the worker fails the job WITHOUT an automatic retry — the LLM runs once.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

# Register the ORM model that the worker flushes (the worker is the first place a
# campaign row is written; the API registers it via its full router import).
from aicmo.modules.campaigns import models as _campaign_models  # noqa: F401
from aicmo.modules.campaigns import service as campaigns_service
from aicmo.modules.campaigns.schemas import GenerateCampaignRequest
from aicmo.modules.generation.service import GenerationResult, register_executor
from aicmo.tenancy.context import TenantContext

CAMPAIGN_JOB_KIND = "campaign"


async def execute(
    session: AsyncSession, tenant: TenantContext, request_payload: dict
) -> GenerationResult:
    payload = GenerateCampaignRequest.model_validate(request_payload)
    campaign_id = await campaigns_service.execute_campaign_generation(
        session, tenant=tenant, payload=payload
    )
    return GenerationResult(
        content_id=campaign_id,
        summary={
            "campaign_type": payload.campaign_type,
            "duration_days": payload.duration_days,
        },
    )


register_executor(CAMPAIGN_JOB_KIND, execute)
