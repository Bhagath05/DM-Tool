from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, Text, text
from sqlalchemy.dialects.postgresql import CITEXT, UUID
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base, TimestampMixin


class User(Base, TimestampMixin):
    """Mirror of Clerk identity. One row per signed-up human.

    Lazy-created on first authenticated request (see users.service.
    get_or_create_from_clerk) AND via the Clerk webhook (when wired in a
    later slice). Both paths converge on the same row keyed by
    clerk_user_id.

    `email` is mirrored from Clerk so we can drive invites and team
    listings without round-tripping. It's kept in sync via the webhook;
    not authoritative.
    """

    __tablename__ = "users"
    # P0-4B — declare existing DB partial index alongside existing constraint.
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'suspended', 'deleted')",
            name="ck_users_status",
        ),
        Index(
            "ix_users_status_active",
            "status",
            postgresql_where=text("((status)::text <> 'deleted'::text)"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Legacy Clerk `sub` claim. Retained (nullable) across the first-party auth
    # migration so historical rows and any external references survive; new
    # first-party accounts leave it NULL. No longer the authentication key.
    clerk_user_id: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    # CITEXT in the DB (case-insensitive uniqueness + comparison). Declared as
    # CITEXT (P0-4B) so ORM metadata matches the DB; still a plain str in Python.
    email: Mapped[str] = mapped_column(CITEXT, unique=True)
    display_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # First-party authentication. `password_hash` is an Argon2id PHC string
    # (never plaintext, never reversible); NULL means the account has no DM Tool
    # password yet. `email_verified_at` gates sign-in; `password_changed_at`
    # supports "sessions invalidated after a password change" auditing.
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
