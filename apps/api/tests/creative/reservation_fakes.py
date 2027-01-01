"""CS-4.3.3 — an in-memory stand-in for ``aicmo.modules.billing.reservation`` for
gateway unit tests that drive the lifecycle with a fake session (no SQL).

PostgreSQL-backed tests use the real module; this fake only records which
reservation calls the gateway made, so lifecycle tests can assert them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from aicmo.modules.billing import reservation as real


class FakeReservations(SimpleNamespace):
    def __init__(self) -> None:
        super().__init__(
            CREATIVE_SETTLE=real.CREATIVE_SETTLE,
            CREATIVE_RELEASE=real.CREATIVE_RELEASE,
            CREATIVE_RETAIN=real.CREATIVE_RETAIN,
            CreativePeriod=real.CreativePeriod,
            DailyImageLimitError=real.DailyImageLimitError,
            OrgBudgetUnverifiableError=real.OrgBudgetUnverifiableError,
            ReservationUnavailableError=real.ReservationUnavailableError,
        )
        self.reserved: list[dict[str, Any]] = []
        self.transitions: list[tuple[Any, str | None, str | None]] = []

    async def resolve_creative_period(self, organization_id) -> real.CreativePeriod:
        return real.CreativePeriod("early_access", datetime.now(UTC), None)

    async def reserve_creative_job(self, session, **kwargs) -> None:
        self.reserved.append(kwargs)

    async def apply_creative_reservation(
        self, session, *, creative_generation_job_id, target, reason
    ) -> str | None:
        if target is not None:
            self.transitions.append((creative_generation_job_id, target, reason))
        return target

    @property
    def targets(self) -> list[str | None]:
        return [t for _, t, _ in self.transitions]


def install(monkeypatch, service_module) -> FakeReservations:
    fake = FakeReservations()
    monkeypatch.setattr(service_module, "billing_reservation", fake)
    return fake
