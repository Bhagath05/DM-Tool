"""ORM model for generic asynchronous generation jobs."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, text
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
