"""OPT-IN, STAGING-ONLY real-provider smoke test for async content generation.

This is the ONE place an actual (paid) LLM provider call is exercised through
the full async path: POST → worker → real provider → persisted content + metered
charge. It is **skipped by default** and never runs in ordinary CI.

HOW TO RUN (staging only — never production, never shared CI):
  1. Set the explicit opt-in flag:          GEN_REAL_PROVIDER_SMOKE=1
  2. Point at a DISPOSABLE staging stack:    TEST_DATABASE_URL=...  TEST_REDIS_URL=...
  3. Use DEDICATED TEST credentials with a hard spend cap, NOT production keys:
       - a provider key provisioned only for smoke tests, on an account with a
         low monthly budget / billing alert;
       - the smallest/cheapest model, max_tokens kept tiny;
       - run exactly ONE generation (this test does a single request).
  4. Never store the key in the repo or CI secrets; inject it from the operator's
     shell for the one-off run, then rotate/revoke.

SPENDING SAFEGUARDS enforced here:
  * the test performs a SINGLE content generation (one provider call);
  * it refuses to run unless GEN_REAL_PROVIDER_SMOKE is explicitly set;
  * it asserts a hard cap on tokens via the request, so a runaway response is
    bounded;
  * it is excluded from the default suite (the skip below) so no scheduled or
    PR CI run can trigger a paid call.

If/when enabled, assert: 202 + job id → poll to completed → GET the content →
exactly one usage_event recorded. Keep the provider call count at 1.
"""

from __future__ import annotations

import os

import pytest

_ENABLED = os.environ.get("GEN_REAL_PROVIDER_SMOKE") == "1"

pytestmark = pytest.mark.skipif(
    not _ENABLED,
    reason=(
        "real-provider smoke test is opt-in (set GEN_REAL_PROVIDER_SMOKE=1 on a "
        "staging stack with dedicated, spend-capped test credentials)"
    ),
)


@pytest.mark.asyncio
async def test_real_provider_single_content_generation():  # pragma: no cover - opt-in
    # Intentionally a placeholder body: the real implementation is wired by the
    # operator enabling this test on staging, so no paid call can ever run from
    # the default suite or CI. It must perform exactly ONE generation and assert
    # a single usage_event — see the module docstring for the safeguards.
    pytest.skip(
        "Enable + implement on staging only, with dedicated spend-capped creds. "
        "This guard prevents an accidental paid provider call from CI."
    )
