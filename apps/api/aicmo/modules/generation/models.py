"""ORM model for generic asynchronous generation jobs."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TenantMixin, TimestampMixin

# Lifecycle. queued -> running -> completed | failed.
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING)
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED)


class GenerationJob(Base, TenantMixin, TimestampMixin):
    """One asynchronous generation unit of work for a brand.

    Kind-discriminated (``content`` today; ads/visuals/campaign/strategy later)
    so a single table serves every generator — no per-module job tables. The
    row IS the source of truth for status and the pointer to the produced asset
    (``result_content_id``); Redis only carries the transport signal.
    """

    __tablename__ = "generation_jobs"
    __table_args__ = (
        # DB-enforced idempotency: at most ONE active job per (brand,
        # idempotency_key). A duplicate submit (double-click / client retry)
        # with the same key reuses the live job instead of starting a second
        # generation — so retries/duplicates can't create duplicate charges or
        # generations.
        Index(
            "uq_generation_jobs_active_idem",
            "brand_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text(
                "status IN ('queued', 'running') AND idempotency_key IS NOT NULL"
            ),
        ),
        Index("ix_generation_jobs_brand_status", "brand_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Server-authored actor identity (NEVER client-supplied). Lets the worker
    # reconstruct the exact tenant actor for faithful audit + ownership writes.
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    member_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    kind: Mapped[str] = mapped_column(String(32))  # content|ad|visual|campaign|strategy
    status: Mapped[str] = mapped_column(
        String(16), default=STATUS_QUEUED, server_default=STATUS_QUEUED, index=True
    )
    # Client idempotency token (optional). Scopes the active-job uniqueness.
    idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # The validated request that produced this job (e.g. a GenerateRequest).
    request_payload: Mapped[dict] = mapped_column(JSONB)

    # On success: the produced asset's id + a small, non-sensitive summary.
    result_content_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    result_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # On failure: category (exception class) + a bounded message (never secrets).
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------
#  Provider-operation ledger (P0-4F.17C)
# ---------------------------------------------------------------------

# Durable states for one logical external provider operation.
POP_CREATED = "created"
POP_SUBMITTED = "submitted"
POP_SUCCEEDED = "succeeded"
POP_FAILED = "failed"
POP_UNKNOWN = "unknown"
POP_RECONCILIATION_REQUIRED = "reconciliation_required"
PROVIDER_OP_STATES = (
    POP_CREATED,
    POP_SUBMITTED,
    POP_SUCCEEDED,
    POP_FAILED,
    POP_UNKNOWN,
    POP_RECONCILIATION_REQUIRED,
)
# States from which a fresh automatic paid re-invocation is PROHIBITED (the prior
# attempt may already have reached — and been billed by — the provider).
PROVIDER_OP_NON_RETRIABLE = (
    POP_SUBMITTED,
    POP_SUCCEEDED,
    POP_FAILED,
    POP_UNKNOWN,
    POP_RECONCILIATION_REQUIRED,
)


class ProviderOperation(Base, TenantMixin, TimestampMixin):
    """Durable control-plane record of ONE logical external provider operation
    within a generation job (P0-4F.17C).

    Purpose: recovery + reconciliation. It makes a crash in the
    ``provider-success → DB-commit`` window recoverable WITHOUT silently
    re-invoking a paid provider, and lets operators correlate provider attempts
    with assets and usage charges. It does NOT guarantee exactly-once external
    execution (OpenAI's server-side idempotency contract is UNCONFIRMED — see
    ``docs/production/P0-4F.17B_PROVIDER_OPERATION_LEDGER_DESIGN.md``).

    Stores NO prompts, responses, credentials or cost — control-plane fields
    only. ``provider``/``model`` are recorded attributes, deliberately NOT part
    of the uniqueness boundary, so a routing change between attempts can never
    fork a second paid logical operation.
    """

    __tablename__ = "provider_operations"
    __table_args__ = (
        # One logical operation per (job, operation). Routing changes do not fork.
        UniqueConstraint(
            "generation_job_id", "operation", name="uq_provider_operations_job_op"
        ),
        # The 17A stable key is 1:1 with (job, operation) — redundant-but-cheap guard.
        UniqueConstraint("idempotency_key", name="uq_provider_operations_idem"),
        Index("ix_provider_operations_job", "generation_job_id"),
        Index("ix_provider_operations_brand_state", "brand_id", "state"),
        # Hot path for the recovery sweep + operator reconciliation (open states).
        Index(
            "ix_provider_operations_open_state",
            "state",
            "updated_at",
            postgresql_where=text(
                "state IN ('submitted', 'unknown', 'reconciliation_required')"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    generation_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("generation_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Logical operation within the job: 'llm' | 'image' | 'image:<slide>' …
    operation: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    # The 17A stable idempotency key (sha256 digest of job_id:operation). Non-sensitive.
    idempotency_key: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(
        String(32), default=POP_CREATED, server_default=POP_CREATED
    )
    # Minimal provider echo for audit (LLM: completion id when captured; images:
    # none for gpt-image-1). NEVER a prompt/response payload.
    provider_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
