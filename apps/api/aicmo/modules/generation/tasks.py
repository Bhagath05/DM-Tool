"""ARQ worker job for generic asynchronous generation.

Registered in aicmo/queue/worker.py as ``run_generation_job`` with an explicit,
bounded timeout + retry budget. Runs under restored tenant scope (@tenant_job);
dispatches to the registered executor for the job's ``kind``.
"""

from __future__ import annotations

import uuid

import structlog

# Import so each kind's executor registers itself with the registry when this
# task module is imported by the worker (and the API).
from aicmo.modules.ads import generation_executor as _ads_executor  # noqa: F401
from aicmo.modules.campaigns import generation_executor as _campaigns_executor  # noqa: F401
from aicmo.modules.content import generation_executor as _content_executor  # noqa: F401
from aicmo.modules.generation import service as generation_service
from aicmo.modules.generation.models import GenerationJob
from aicmo.modules.strategist import generation_executor as _strategist_executor  # noqa: F401
from aicmo.modules.visuals import generation_executor as _visuals_executor  # noqa: F401
from aicmo.queue.context import tenant_job
from aicmo.queue.enqueue import TenantEnvelope
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()


@tenant_job
async def run_generation_job(ctx, session, tenant: TenantEnvelope, job_id: str) -> dict:
    """Execute one generation job under restored tenant scope."""
    jid = uuid.UUID(job_id)

    # Reconstruct the full tenant actor. org/brand/user come from the trusted
    # envelope; member_id from the server-authored job row (faithful audit).
    job = await session.get(GenerationJob, jid)
    member_id = job.member_id if job is not None else None

    tenant_ctx = TenantContext(
        user_id=str(tenant.user_uuid),  # == str(user.id) under first-party auth
        user_uuid=tenant.user_id_uuid(),
        organization_id=tenant.org_uuid(),
        brand_id=tenant.brand_uuid(),
        member_id=member_id or tenant.user_id_uuid(),
        role_slugs=frozenset(tenant.role_slugs),
        permissions=frozenset(),
    )
    result = await generation_service.execute_job(session, tenant=tenant_ctx, job_id=jid)

    # P0-5C.2 — best-effort, fully isolated creative-recommendation follow-up.
    # Runs ONLY after a successful completion, in its OWN session; any failure is
    # swallowed and NEVER fails the job, removes the asset, consumes quota, or
    # triggers a provider retry (the asset transaction has already committed).
    if result.get("status") == "completed":
        from aicmo.modules.advisor.creative_recommendation_builder import try_build_for_job

        await try_build_for_job(tenant_ctx, jid)

    return result
