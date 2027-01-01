"""Phase 10.2d — OrganizationInvite ORM.

The invite row is the source of truth for "this email has been promised
the X role on org Y". Once accepted, the actual authority comes from
the OrganizationMember + MemberRole rows that the acceptance flow
creates — the invite row is then a historical record.

Notable column choices documented in the migration file (0026); ORM
mirror is intentionally thin.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base


class OrganizationInvite(Base):
    __tablename__ = "organization_invite"
    # P0-4B — declare existing DB objects: the partial expression index on
    # lower(email), and BOTH DB objects on token_hash (the unique index
    # ix_org_invite_token_hash and the unique constraint
    # organization_invite_token_hash_key). token_hash's column-level unique=True
    # is dropped below since the constraint is now declared explicitly here.
    __table_args__ = (
        Index("ix_org_invite_org_status", "organization_id", "status", "created_at"),
        Index("ix_org_invite_token_hash", "token_hash", unique=True),
        UniqueConstraint("token_hash", name="organization_invite_token_hash_key"),
        Index("ix_organization_invite_accepted_by_user_id", "accepted_by_user_id"),
        Index("ix_organization_invite_invited_by_user_id", "invited_by_user_id"),
        Index("ix_organization_invite_revoked_by_user_id", "revoked_by_user_id"),
        Index(
            "uq_org_invite_one_pending_per_email",
            "organization_id",
            text("lower(email::text)"),
            unique=True,
            postgresql_where=text("((status)::text = 'pending'::text)"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    role_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    invited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="pending"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    accepted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    def __repr__(self) -> str:
        return (
            f"<OrganizationInvite id={self.id} org={self.organization_id} "
            f"email={self.email} role={self.role_slug} status={self.status}>"
        )
