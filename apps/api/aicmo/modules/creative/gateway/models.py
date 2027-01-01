"""CS-1 generation jobs. One row per Auto, Manual, or Compare request."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TenantMixin, TimestampMixin


class CreativeGenerationJob(Base, TimestampMixin, TenantMixin):
    __tablename__ = "creative_generation_job"
    # P0-4B — declare existing DB (custom-named) brand index; drop the redundant
    # default-named single-col brand_id index via the override below.
    __table_args__ = (
        Index("ix_creative_generation_job_brand", "brand_id"),
        # CS-4.1b.1 (migration 0093) — request idempotency. No status predicate on
        # purpose: a key bound to a job in ANY lifecycle state can never start a
        # second (paid) job.
        Index(
            "uq_creative_generation_job_idem",
            "organization_id",
            "brand_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    brand_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("brands.id", ondelete="CASCADE"), nullable=False
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mode: Mapped[str] = mapped_column(String(16))
    task: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    prompt: Mapped[str] = mapped_column(Text)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    results: Mapped[list[Any]] = mapped_column(JSONB, server_default="[]")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, server_default="0")
    # CS-4.1b.1 — declared only; not read or written until CS-4.1b.3. NULL means a
    # keyless (pre-CS-4.1b) request.
    idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Versioned one-way SHA-256 of the canonical request (e.g. "v1:<hex>"), never
    # raw prompt text.
    request_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
