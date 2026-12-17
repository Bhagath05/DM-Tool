"""Registers strategist generation as a generation-job executor (P0-2E).

Imported by the generation worker task so the worker can run ``kind="strategy"``
jobs. The executor adds its writes to the caller's session and never commits —
the generation-job runner commits the strategy record update together with the
job's completion atomically.

Strategy generation is a SINGLE LLM call that fills in a pre-created ``pending``
``MarketingStrategyRecord`` (created atomically with the job at submission). It
has NO billing/metering, NO external side effects, and does NOT call
content/ads/visuals/campaign generation — so there are no child jobs and no
duplicate-generation risk. A day-count style terminal classification is not
needed (the operation is pure and side-effect-free).
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.modules.generation.service import GenerationResult, register_executor

# Register the ORM model the worker flushes/updates (the record is created at
# submission; the worker updates it — import so the metadata is present).
from aicmo.modules.strategist import models as _strategy_models  # noqa: F401
from aicmo.modules.strategist.service import (
    STRATEGY_JOB_KIND,
    execute_strategy_generation,
)
from aicmo.tenancy.context import TenantContext


async def execute(
    session: AsyncSession, tenant: TenantContext, request_payload: dict
) -> GenerationResult:
    record_id = await execute_strategy_generation(
        session, tenant=tenant, payload=request_payload
    )
    return GenerationResult(content_id=record_id, summary={"kind": STRATEGY_JOB_KIND})


register_executor(STRATEGY_JOB_KIND, execute)
