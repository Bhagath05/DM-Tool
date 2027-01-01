from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from aicmo.db.base import Base


class RateLimitBucket(Base):
    """Postgres-backed fixed-window rate limiter.

    One row per (key, window_start). Composite uniqueness lets us UPSERT
    cheaply. Cleanup happens opportunistically — see `rate_limit.cleanup_stale`.
    """

    __tablename__ = "rate_limit_buckets"
    # P0-4B — declare the existing DB (custom-named) single-col indexes here and
    # drop the default-named column index flags below, so ORM metadata matches.
    __table_args__ = (
        UniqueConstraint("key", "window_start", name="uq_rl_key_window"),
        Index("ix_rl_key", "key"),
        Index("ix_rl_window", "window_start"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(255))
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer, default=0)
