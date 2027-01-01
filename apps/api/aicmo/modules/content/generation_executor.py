"""Registers content generation as a generation-job executor (P0-2A).

Imported by the generation worker task so the worker can run ``kind="content"``
jobs. The executor adds its writes to the caller's session and never commits —
the generation-job runner commits the content + its metered charge + the job's
completion atomically.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

# Register the ORM models that GeneratedContent FK-references so the worker can
# flush a generated row (the worker is the first place that writes one). The API
# registers these via its full router import; the worker needs them explicitly.
from aicmo.modules.content import ops_models as _content_ops_models  # noqa: F401
from aicmo.modules.content import service as content_service
from aicmo.modules.content.schemas import GenerateRequest
from aicmo.modules.generation.service import GenerationResult, register_executor
from aicmo.tenancy.context import TenantContext

CONTENT_JOB_KIND = "content"


async def execute(
    session: AsyncSession, tenant: TenantContext, request_payload: dict
) -> GenerationResult:
    payload = GenerateRequest.model_validate(request_payload)
    content_id = await content_service.execute_content_generation(
        session, tenant=tenant, payload=payload
    )
    return GenerationResult(
        content_id=content_id,
        summary={"content_type": payload.content_type, "platform": payload.platform},
    )


register_executor(CONTENT_JOB_KIND, execute)
