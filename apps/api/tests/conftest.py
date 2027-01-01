"""Shared pytest fixtures.

Kept minimal — we don't yet have a Postgres test harness, so most
backend tests are pure-function unit tests. When we add a Postgres
fixture later, it'll live here.
"""

from __future__ import annotations

import pytest

# P0-4B — register EVERY ORM model on Base.metadata for the whole test session
# (same authoritative registry env.py and main.py use). Without this, tests that
# import only a subset of models can't resolve cross-module foreign keys (e.g.
# campaign_plans.objective_id → growth_objective).
import aicmo.db.registry  # noqa: E402, F401


@pytest.fixture(autouse=True)
def _env_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin API_ENV=development so tests don't trip the production guard."""
    monkeypatch.setenv("API_ENV", "development")
    # Clear any cached settings so the next get_settings() picks up the env.
    from aicmo.config import get_settings

    get_settings.cache_clear()
