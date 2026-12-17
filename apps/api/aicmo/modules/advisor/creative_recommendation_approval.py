"""P0-5E.3 — creative-variant approval request (reuses agent_action_approvals).

Builds an approval proposal for the EXACT variant currently persisted on a
``CreativeRecommendation`` — the variant key, recommendation, job and result ref
are all read from the authoritative record server-side (never the client) and
folded into the existing exact-action fingerprint via the ``publish_creative_variant``
consequential tool. This milestone creates/approves/reads proposals only; it NEVER
executes or publishes.

Deduplication (G2) of ACTIVE proposals is DB-enforced by a tool-scoped partial
unique index on the fingerprint; a concurrent duplicate is caught and the existing
proposal is returned. The stale-binding check (``check_bound_variant_current``) is
used by the approval service so a selection changed after the proposal can never be
authorized by the old proposal.
"""

from __future__ import annotations

import uuid

import structlog
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.agent.consequential_tools import PUBLISH_CREATIVE_VARIANT, get_action_registry
from aicmo.agent.types import OperationClass
from aicmo.modules.advisor.creative_recommendation_models import CR_READY, CreativeRecommendation
from aicmo.modules.advisor.creative_recommendation_select import (
    _load_output,
    enumerate_variant_keys,
)
from aicmo.modules.agent_actions import fingerprint as fp
from aicmo.modules.agent_actions import service as approval_service
from aicmo.modules.agent_actions.enums import ApprovalStatus
from aicmo.modules.agent_actions.models import AgentActionApproval
from aicmo.modules.agent_actions.schemas import ProposeActionRequest
from aicmo.modules.generation.models import STATUS_COMPLETED, GenerationJob
from aicmo.tenancy.context import TenantContext

log = structlog.get_logger()

_ACTIVE = (ApprovalStatus.PENDING.value, ApprovalStatus.APPROVED.value)


async def _load_recommendation(
    session: AsyncSession, *, tenant: TenantContext, job: GenerationJob
) -> CreativeRecommendation:
    cr = await session.scalar(
        select(CreativeRecommendation)
        .where(
            CreativeRecommendation.generation_job_id == job.id,
            CreativeRecommendation.organization_id == tenant.organization_id,
            CreativeRecommendation.brand_id == tenant.brand_id,
            CreativeRecommendation.status == CR_READY,
        )
        .order_by(CreativeRecommendation.created_at.desc())
        .limit(1)
    )
    if cr is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No recommendation for this job.")
    return cr


def _action_input(cr: CreativeRecommendation, variant_key: str) -> dict:
    """Server-built, authoritative action input — all fields from the persisted
    record. Folded verbatim into the fingerprint, so the variant is bound."""
    return {
        "generation_job_id": str(cr.generation_job_id),
        "creative_recommendation_id": str(cr.id),
        "result_kind": cr.result_kind,
        "result_id": str(cr.result_id),
        "variant_key": variant_key,
    }


async def _fingerprint_for(tenant: TenantContext, brand_id: uuid.UUID, action_input: dict) -> str:
    """The exact fingerprint propose_action would compute (validate → canonical
    dump → hash), so the dedup fast-path matches the stored value."""
    registry = get_action_registry()
    tool = registry.resolve_tool(PUBLISH_CREATIVE_VARIANT)
    validated = registry.validate_input(tool, action_input)
    return fp.fingerprint_action(
        organization_id=tenant.organization_id,
        brand_id=brand_id,
        tool_name=tool.name,
        operation_class=OperationClass.CONSEQUENTIAL.value,
        action_input=validated.model_dump(mode="json"),
    )


async def request_variant_approval(
    session: AsyncSession, *, tenant: TenantContext, job: GenerationJob, request_id: str | None = None
) -> AgentActionApproval:
    """Create (or return the existing active) approval proposal for the variant
    currently selected on this job's recommendation. `job` is tenant-verified by
    the caller. Never executes."""
    if tenant.brand_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A brand must be selected.")
    if job.status != STATUS_COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Generation is not complete.")

    cr = await _load_recommendation(session, tenant=tenant, job=job)
    selected = cr.selected_variant_key
    if not selected:
        raise HTTPException(status.HTTP_409_CONFLICT, "Select a variant before requesting approval.")

    # The selected variant must still exist in the authoritative asset output.
    output = await _load_output(
        session, result_kind=cr.result_kind, result_id=cr.result_id, brand_id=cr.brand_id
    )
    if selected not in enumerate_variant_keys(output):
        raise HTTPException(status.HTTP_409_CONFLICT, "The selected variant is no longer available.")

    action_input = _action_input(cr, selected)
    fingerprint = await _fingerprint_for(tenant, cr.brand_id, action_input)

    # Dedup fast-path: return an existing ACTIVE proposal for this exact action.
    existing = await session.scalar(
        select(AgentActionApproval).where(
            AgentActionApproval.organization_id == tenant.organization_id,
            AgentActionApproval.brand_id == cr.brand_id,
            AgentActionApproval.tool_name == PUBLISH_CREATIVE_VARIANT,
            AgentActionApproval.action_fingerprint == fingerprint,
            AgentActionApproval.status.in_(_ACTIVE),
        )
    )
    if existing is not None:
        return existing

    req = ProposeActionRequest(
        tool_name=PUBLISH_CREATIVE_VARIANT,
        arguments=action_input,
        reason="Publish the selected creative variant.",
        expected_effect="If approved and later executed, the selected variant would be published.",
    )
    # The tool-scoped partial unique index enforces dedup under concurrency: a
    # racing duplicate raises IntegrityError inside a SAVEPOINT; we recover the
    # winner. Never execute.
    try:
        async with session.begin_nested():
            row = await approval_service.propose_action(
                session, tenant=tenant, request=req, request_id=request_id
            )
        return row
    except Exception:  # unique-violation race (or any propose failure) → recover the winner
        winner = await session.scalar(
            select(AgentActionApproval).where(
                AgentActionApproval.organization_id == tenant.organization_id,
                AgentActionApproval.brand_id == cr.brand_id,
                AgentActionApproval.tool_name == PUBLISH_CREATIVE_VARIANT,
                AgentActionApproval.action_fingerprint == fingerprint,
                AgentActionApproval.status.in_(_ACTIVE),
            )
        )
        if winner is not None:
            return winner
        raise


async def check_bound_variant_current(
    session: AsyncSession, *, tenant: TenantContext, action_input: dict
) -> str | None:
    """Return a reason string if the proposal's bound variant is no longer the
    recommendation's current selection (or no longer exists), else None. Used by
    the approval service to block approving a stale creative proposal."""
    try:
        rec_id = uuid.UUID(str(action_input.get("creative_recommendation_id")))
        bound_variant = str(action_input.get("variant_key"))
    except (ValueError, TypeError):
        return "malformed creative action binding"
    cr = await session.scalar(
        select(CreativeRecommendation).where(
            CreativeRecommendation.id == rec_id,
            CreativeRecommendation.organization_id == tenant.organization_id,
            CreativeRecommendation.brand_id == tenant.brand_id,
        )
    )
    if cr is None:
        return "recommendation not found for this tenant"
    if cr.selected_variant_key != bound_variant:
        return "the selected variant changed after this approval was requested"
    output = await _load_output(
        session, result_kind=cr.result_kind, result_id=cr.result_id, brand_id=cr.brand_id
    )
    if bound_variant not in enumerate_variant_keys(output):
        return "the bound variant no longer exists on the asset"
    return None
