"""CS-4.3.3 — atomic financial reservation lifecycle for Creative Gateway jobs.

Real PostgreSQL throughout (advisory locks, constraints and concurrency cannot be
faked); the provider is always a fake — no paid call is possible from this file.

Policies under test: 20 accepted image-generation attempts per (organization,
user, UTC calendar day); replays never reserve; provider never reached or an
explicit refusal → released; ambiguous → retained; provider returned a result
(including an unusable one) → consumed, with exactly one usage event.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

from aicmo.modules.billing import reservation as rsv
from aicmo.modules.creative.gateway import service
from aicmo.modules.creative.gateway.executor import (
    GenerationOutcomeUnknownError,
    GenerationRejectedError,
    GenerationResultUnusableError,
)
from tests.creative import test_gateway_idempotency_service as _harness
from tests.creative.test_gateway_idempotency_service import (
    _BODY,
    _URL,
    MODEL_ID,
    _as_user,
    _client,
    _count_jobs,
    _hdr,
    _key,
)

http_env = _harness.http_env
pg_scope = _harness.pg_scope
_gateway_configured = _harness._gateway_configured  # autouse: OpenAI key + studio flag

pytestmark = pytest.mark.skipif(not _harness._pg_reachable(), reason="needs real Postgres")

CAP = 20


# ---------------------------------------------------------------- helpers
async def _q(sql: str, **params: Any):
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        result = await s.execute(text(sql), params)
        rows = result.all() if result.returns_rows else []
        await s.commit()
    return rows


async def _reservations(org: uuid.UUID) -> list[Any]:
    return await _q(
        "SELECT state, quantity, user_id, brand_id, creative_generation_job_id, "
        "generation_job_id, usage_kind, reconcile_reason FROM quota_reservation "
        "WHERE organization_id = :o ORDER BY created_at",
        o=org,
    )


async def _usage(org: uuid.UUID) -> tuple[int, int]:
    (row,) = await _q(
        "SELECT count(*), COALESCE(sum(quantity), 0) FROM usage_event "
        "WHERE organization_id = :o AND kind = 'image_generation'",
        o=org,
    )
    return int(row[0]), int(row[1])


async def _attempts_today(org: uuid.UUID, user: uuid.UUID) -> int:
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        start = await rsv._utc_day_start(s)
        return await rsv.daily_image_attempts(s, organization_id=org, user_id=user, day_start=start)


_SEED_DAY = {
    "today": "now()",
    "midnight": "(date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')",
    "yesterday": "(date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') - interval '1 second'",
}


async def _seed_attempts(
    org: uuid.UUID,
    brand: uuid.UUID,
    user: uuid.UUID,
    n: int,
    *,
    when: str = "today",
    state: str = "settled",
) -> None:
    """n prior gateway jobs, each with its own reservation, stamped ``when``."""
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        for _ in range(n):
            job = uuid.uuid4()
            await s.execute(
                text(
                    "INSERT INTO creative_generation_job (id, organization_id, brand_id, mode, task, "
                    "status, prompt) VALUES (:j, :o, :b, 'auto', 'image.generate', 'succeeded', 'p')"
                ),
                {"j": job, "o": org, "b": brand},
            )
            await s.execute(
                text(
                    "INSERT INTO quota_reservation (organization_id, brand_id, creative_generation_job_id, "
                    "user_id, usage_kind, quantity, period_start, state, created_at) VALUES "
                    f"(:o, :b, :j, :u, 'image_generation', 1, now(), :st, {_SEED_DAY[when]})"
                ),
                {"o": org, "b": brand, "j": job, "u": user, "st": state},
            )
        await s.commit()


def _provider(monkeypatch, outcome: Any = None) -> dict[str, int]:
    """Replace the fake provider with one that raises/returns ``outcome``."""
    calls = {"n": 0}

    async def fake_generate(model, *, prompt, aspect_ratio, resolution):
        calls["n"] += 1
        if isinstance(outcome, BaseException):
            raise outcome
        from aicmo.modules.creative.gateway.executor import GenerationOutput

        return GenerationOutput(
            image_bytes=b"\x89PNG-test",
            mime="image/png",
            width=1024,
            height=1024,
            cost_cents=None,
            duration_ms=10,
            model=MODEL_ID,
            provider="openai",
            usage_tokens=1492,
        )

    monkeypatch.setattr(service, "generate_image", fake_generate)
    return calls


async def _post(ws, *, key: str | None = None, body: dict | None = None, extra: dict | None = None):
    headers = _hdr(ws, extra={**({"Idempotency-Key": key} if key else {}), **(extra or {})})
    async with _client() as c:
        return await c.post(_URL, headers=headers, json=body or _BODY)


def _assert_daily_limit(r) -> None:
    assert r.status_code == 429, r.text
    body = r.json()
    assert set(body) == {"detail", "scope", "code", "limit", "resets_at"}  # nothing else leaks
    assert body["code"] == "daily_image_limit_reached" and body["scope"] == "image_daily"
    assert body["limit"] == CAP and "midnight UTC" in body["detail"]
    assert body["resets_at"].endswith("T00:00:00+00:00")
    assert 0 < int(r.headers["retry-after"]) <= 86_400


# =========================================================================
#  Reservation lifecycle
# =========================================================================
@pytest.mark.asyncio
async def test_new_job_and_its_reservation_are_created_together(http_env):
    ws = await http_env.workspace("life-new")
    _as_user(ws.user_id)
    r = await _post(ws, key=_key())
    assert r.status_code == 201, r.text
    (res,) = await _reservations(ws.org_id)
    assert str(res.creative_generation_job_id) == r.json()["id"]
    assert res.generation_job_id is None and res.usage_kind == "image_generation"
    assert (res.user_id, res.brand_id, res.quantity) == (ws.user_id, ws.brand_id, 1)
    assert res.state == "settled" and res.reconcile_reason == "provider_returned_result"
    assert await _usage(ws.org_id) == (1, 1)  # consumed exactly once


@pytest.mark.asyncio
async def test_reservation_insert_failure_rolls_back_the_job(pg_scope, monkeypatch):
    calls = _provider(monkeypatch)
    tenant = await pg_scope()
    # A user that does not exist → the reservation's FK rejects the insert.
    from types import SimpleNamespace

    ghost = SimpleNamespace(**{**vars(tenant), "user_uuid": uuid.uuid4()})
    with pytest.raises(rsv.ReservationUnavailableError):
        await _harness._submit(ghost, _key())
    assert await _count_jobs(tenant.organization_id) == 0
    assert await _reservations(tenant.organization_id) == []
    assert calls["n"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "state", "reason_part", "usage"),
    [
        (
            GenerationRejectedError("unreachable", code="not_submitted", provider_attempts=3),
            "released",
            "not_submitted",
            (0, 0),
        ),
        (
            GenerationRejectedError(
                "refused", code="content_policy_violation", provider_attempts=1
            ),
            "released",
            "content_policy_violation",
            (0, 0),
        ),
        (
            GenerationOutcomeUnknownError("deadline", code="local_deadline", provider_attempts=1),
            "reconciliation_required",
            "provider_outcome_uncertain",
            (0, 0),
        ),
        (
            GenerationResultUnusableError(
                "no image", code="result_unusable", provider_attempts=1, usage_tokens=9
            ),
            "settled",
            "provider_returned_result",
            (1, 1),
        ),
        (None, "settled", "provider_returned_result", (1, 1)),
    ],
    ids=["never-reached", "policy-refusal", "ambiguous", "unusable-result", "success"],
)
async def test_provider_outcome_drives_the_reservation(
    http_env, monkeypatch, outcome, state, reason_part, usage
):
    calls = _provider(monkeypatch, outcome)
    ws = await http_env.workspace("life-out")
    _as_user(ws.user_id)
    r = await _post(ws, key=_key())
    assert r.status_code == 201, r.text
    (res,) = await _reservations(ws.org_id)
    assert res.state == state and reason_part in (res.reconcile_reason or "")
    assert await _usage(ws.org_id) == usage
    assert calls["n"] == 1
    counted = 0 if state == "released" else 1  # released never counts toward the cap
    assert await _attempts_today(ws.org_id, ws.user_id) == counted


@pytest.mark.asyncio
async def test_storage_failure_after_provider_success_keeps_it_consumed(http_env, monkeypatch):
    class _FailingStorage(_harness.MemStorage):
        def put(self, *, key: str, data: bytes, content_type: str):
            raise OSError("object storage down")

    monkeypatch.setattr(service, "get_storage_backend", lambda: _FailingStorage())
    ws = await http_env.workspace("life-store")
    _as_user(ws.user_id)
    r = await _post(ws, key=_key())
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "recovering"  # captured, not yet stored
    (res,) = await _reservations(ws.org_id)
    assert res.state == "settled" and await _usage(ws.org_id) == (1, 1)


@pytest.mark.asyncio
async def test_lifecycle_transitions_are_idempotent(http_env):
    from aicmo.db.session import SessionLocal

    ws = await http_env.workspace("life-idem")
    _as_user(ws.user_id)
    job_id = uuid.UUID((await _post(ws, key=_key())).json()["id"])
    for target in (rsv.CREATIVE_SETTLE, rsv.CREATIVE_RELEASE, rsv.CREATIVE_RETAIN):
        async with SessionLocal() as s:
            assert (
                await rsv.apply_creative_reservation(
                    s, creative_generation_job_id=job_id, target=target, reason="again"
                )
                is None
            )  # already settled: nothing changes
            await s.commit()
    (res,) = await _reservations(ws.org_id)
    assert res.state == "settled" and await _usage(ws.org_id) == (1, 1)


@pytest.mark.asyncio
async def test_a_retained_reservation_is_never_auto_released(http_env, monkeypatch):
    from aicmo.db.session import SessionLocal

    _provider(
        monkeypatch, GenerationOutcomeUnknownError("t", code="local_deadline", provider_attempts=1)
    )
    ws = await http_env.workspace("life-keep")
    _as_user(ws.user_id)
    job_id = uuid.UUID((await _post(ws, key=_key())).json()["id"])
    async with SessionLocal() as s:
        assert (
            await rsv.apply_creative_reservation(
                s, creative_generation_job_id=job_id, target=rsv.CREATIVE_RELEASE, reason="x"
            )
            is None
        )
        await s.commit()
    (res,) = await _reservations(ws.org_id)
    assert res.state == "reconciliation_required"


# =========================================================================
#  Daily cap: 20 per (organization, user, UTC day)
# =========================================================================
@pytest.mark.asyncio
async def test_19_used_then_one_more_is_accepted_and_the_next_rejected(http_env):
    ws = await http_env.workspace("cap-19")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP - 1)
    assert (await _post(ws, key=_key())).status_code == 201
    _assert_daily_limit(await _post(ws, key=_key()))


@pytest.mark.asyncio
async def test_20_used_rejects_before_any_job_or_provider_call(http_env):
    ws = await http_env.workspace("cap-20")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP)
    jobs_before = await _count_jobs(ws.org_id)
    for _ in range(3):  # rejected requests never count
        _assert_daily_limit(await _post(ws, key=_key()))
    assert await _count_jobs(ws.org_id) == jobs_before
    assert await _attempts_today(ws.org_id, ws.user_id) == CAP
    assert http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_attempts_before_utc_midnight_do_not_count_today(http_env):
    ws = await http_env.workspace("cap-utc")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP, when="yesterday")
    assert (await _post(ws, key=_key())).status_code == 201  # a new UTC day


@pytest.mark.asyncio
async def test_an_attempt_at_exactly_utc_midnight_counts_today(http_env):
    ws = await http_env.workspace("cap-mid")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP, when="midnight")
    _assert_daily_limit(await _post(ws, key=_key()))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "accepted"),
    [("released", True), ("expired", True), ("reconciliation_required", False), ("active", False)],
)
async def test_only_counted_states_consume_the_cap(http_env, state, accepted):
    ws = await http_env.workspace("cap-st")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP, state=state)
    r = await _post(ws, key=_key())
    if accepted:
        assert r.status_code == 201, r.text
    else:
        _assert_daily_limit(r)


@pytest.mark.asyncio
async def test_three_concurrent_requests_at_19_accept_exactly_one(http_env):
    ws = await http_env.workspace("cap-race")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP - 1)
    rs = await asyncio.gather(*(_post(ws, key=_key()) for _ in range(3)))  # three tabs
    codes = sorted(r.status_code for r in rs)
    assert codes == [201, 429, 429], codes
    assert await _attempts_today(ws.org_id, ws.user_id) == CAP
    assert http_env.calls["n"] == 1


@pytest.mark.asyncio
async def test_concurrent_same_key_requests_at_19_reserve_once_and_replay(http_env):
    ws = await http_env.workspace("cap-key")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP - 1)
    key = _key()
    rs = await asyncio.gather(*(_post(ws, key=key) for _ in range(5)))
    codes = [r.status_code for r in rs]
    assert codes.count(201) == 1 and 429 not in codes, codes  # replays are not rejected
    assert await _attempts_today(ws.org_id, ws.user_id) == CAP
    assert http_env.calls["n"] == 1


@pytest.mark.asyncio
async def test_a_replay_at_the_cap_is_still_served(http_env):
    ws = await http_env.workspace("cap-rep")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP - 1)
    key = _key()
    assert (await _post(ws, key=key)).status_code == 201  # 20/20 now
    for _ in range(3):
        assert (await _post(ws, key=key)).status_code == 200  # replay, not a new attempt
    assert await _attempts_today(ws.org_id, ws.user_id) == CAP


@pytest.mark.asyncio
async def test_the_cap_is_per_user_within_an_org(http_env):
    ws = await http_env.workspace("cap-usr")
    other = await http_env.member(ws, "owner")
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP)
    _as_user(ws.user_id)
    _assert_daily_limit(await _post(ws, key=_key()))
    _as_user(other)
    assert (await _post(ws, key=_key())).status_code == 201


@pytest.mark.asyncio
async def test_the_cap_is_per_organization_for_the_same_user(http_env):
    a = await http_env.workspace("cap-oa")
    b = await http_env.workspace("cap-ob", user_id=a.user_id)
    await _seed_attempts(a.org_id, a.brand_id, a.user_id, CAP)
    _as_user(a.user_id)
    _assert_daily_limit(await _post(a, key=_key()))
    assert (await _post(b, key=_key())).status_code == 201


@pytest.mark.asyncio
async def test_concurrent_users_in_one_org_each_get_exactly_their_last_unit(http_env):
    ws = await http_env.workspace("cap-cu")
    other = await http_env.member(ws, "owner")
    for user in (ws.user_id, other):
        await _seed_attempts(ws.org_id, ws.brand_id, user, CAP - 1)

    async def as_user(user):
        # Each request authenticates as its own user (the override is read per request).
        from aicmo.auth.dependencies import AuthContext, require_user
        from aicmo.main import app

        headers = _hdr(ws, extra={"Idempotency-Key": _key()})
        app.dependency_overrides[require_user] = lambda: AuthContext(
            user_id=str(user), user_uuid=user
        )
        async with _client() as c:
            return await c.post(_URL, headers=headers, json=_BODY)

    results = []
    for user in (ws.user_id, other):  # per-user concurrency (overrides are app-global)
        results += await asyncio.gather(as_user(user), as_user(user))
    assert sorted(r.status_code for r in results) == [201, 201, 429, 429]
    assert await _attempts_today(ws.org_id, ws.user_id) == CAP
    assert await _attempts_today(ws.org_id, other) == CAP


@pytest.mark.asyncio
async def test_same_user_concurrently_in_two_orgs_gets_one_per_org(http_env):
    a = await http_env.workspace("cap-2a")
    b = await http_env.workspace("cap-2b", user_id=a.user_id)
    for w in (a, b):
        await _seed_attempts(w.org_id, w.brand_id, a.user_id, CAP - 1)
    _as_user(a.user_id)
    rs = await asyncio.gather(*(_post(w, key=_key()) for w in (a, a, b, b)))
    assert sorted(r.status_code for r in rs) == [201, 201, 429, 429]
    assert await _attempts_today(a.org_id, a.user_id) == CAP
    assert await _attempts_today(b.org_id, a.user_id) == CAP


@pytest.mark.asyncio
async def test_keyless_requests_are_reserved_and_capped_too(http_env):
    ws = await http_env.workspace("cap-nokey")
    _as_user(ws.user_id)
    await _seed_attempts(ws.org_id, ws.brand_id, ws.user_id, CAP - 1)
    assert (await _post(ws)).status_code == 201
    _assert_daily_limit(await _post(ws))


# =========================================================================
#  Organization monetary ceiling (existing org creative budget setting)
# =========================================================================
@pytest.fixture()
def org_budget(monkeypatch):
    from aicmo.config import get_settings

    monkeypatch.setenv("VIDEO_ORG_MONTHLY_BUDGET_CENTS", "100000")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_no_configured_ceiling_does_not_block(http_env):
    ws = await http_env.workspace("bud-none")
    _as_user(ws.user_id)
    assert (await _post(ws, key=_key())).status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize("spent_cents", [0, 10_000_000], ids=["capacity-left", "ceiling-reached"])
async def test_a_configured_ceiling_fails_closed_because_image_cost_is_unknown(
    http_env, org_budget, spent_cents
):
    ws = await http_env.workspace("bud-on")
    _as_user(ws.user_id)
    if spent_cents:
        await _q(
            "INSERT INTO creative_cost_event (id, organization_id, brand_id, media_type, stage, "
            "provider, units, cost_cents) VALUES (gen_random_uuid(), :o, :b, 'video', 'render', "
            "'x', 1, :c)",
            o=ws.org_id,
            b=ws.brand_id,
            c=spent_cents,
        )
    r = await _post(ws, key=_key())
    assert r.status_code == 402, r.text
    assert r.json() == {
        "detail": (
            "Image generation is paused because your organization's spending limit "
            "can't be verified for images yet. Please contact your administrator."
        ),
        "code": "org_budget_unverifiable",
    }
    assert await _count_jobs(ws.org_id) == 0 and http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_concurrent_requests_under_a_configured_ceiling_all_fail_closed(http_env, org_budget):
    ws = await http_env.workspace("bud-race")
    _as_user(ws.user_id)
    rs = await asyncio.gather(*(_post(ws, key=_key()) for _ in range(4)))
    assert [r.status_code for r in rs] == [402] * 4
    assert await _reservations(ws.org_id) == [] and http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_unavailable_financial_data_fails_closed(http_env, monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("subscription lookup failed")

    monkeypatch.setattr(rsv, "_resolve_period", boom)
    ws = await http_env.workspace("bud-down")
    _as_user(ws.user_id)
    r = await _post(ws, key=_key())
    assert r.status_code == 503, r.text
    assert r.json() == {
        "detail": "Image generation is temporarily unavailable. Please try again shortly."
    }
    assert "subscription" not in r.text and "RuntimeError" not in r.text  # nothing internal
    assert await _count_jobs(ws.org_id) == 0 and http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_reserved_and_settled_usage_is_not_double_counted(http_env):
    from aicmo.db.session import SessionLocal

    ws = await http_env.workspace("bud-dbl")
    _as_user(ws.user_id)
    assert (await _post(ws, key=_key())).status_code == 201
    assert await _attempts_today(ws.org_id, ws.user_id) == 1  # daily: the reservation, once
    async with SessionLocal() as s:
        status = await rsv.quota_status(s, organization_id=ws.org_id, usage_kind="image_generation")
    # Plan view: settled usage is counted as committed usage, NOT also as a hold.
    assert status["committed_usage"] == 1 and status["active_reservations"] == 0
    assert status["limit"] is None  # plan level unlimited (no plan_quota rows)


# =========================================================================
#  Reconciliation (backstop sweep)
# =========================================================================
async def _job_with_reservation(
    tenant,
    phase: str,
    *,
    state: str = "active",
    error_code: str | None = None,
    status: str = "running",
) -> uuid.UUID:
    import json

    job = uuid.uuid4()
    rows = [{"model_id": MODEL_ID, "phase": phase, "status": "x", "error_code": error_code}]
    await _q(
        "INSERT INTO creative_generation_job (id, organization_id, brand_id, mode, task, status, "
        "prompt, results) VALUES (:j, :o, :b, 'auto', 'image.generate', :st, 'p', CAST(:r AS jsonb))",
        j=job,
        o=tenant.organization_id,
        b=tenant.brand_id,
        st=status,
        r=json.dumps(rows),
    )
    await _q(
        "INSERT INTO quota_reservation (organization_id, brand_id, creative_generation_job_id, "
        "user_id, usage_kind, quantity, period_start, state) VALUES (:o, :b, :j, :u, "
        "'image_generation', 1, now(), :s)",
        o=tenant.organization_id,
        b=tenant.brand_id,
        j=job,
        u=tenant.user_uuid,
        s=state,
    )
    return job


async def _state(job: uuid.UUID) -> str | None:
    rows = await _q(
        "SELECT state FROM quota_reservation WHERE creative_generation_job_id = :j", j=job
    )
    return rows[0][0] if rows else None


async def _reconcile() -> dict[str, int]:
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        return await rsv.reconcile_creative_reservations(s, batch=1000)


@pytest.mark.asyncio
async def test_reconcile_applies_the_evidence_for_every_gateway_state(pg_scope):
    t = await pg_scope()
    cases = {
        "succeeded": (await _job_with_reservation(t, "stored", status="succeeded"), "settled"),
        "recovering": (
            await _job_with_reservation(t, "storage_pending", status="recovering"),
            "settled",
        ),
        "unusable": (await _job_with_reservation(t, "result_unusable", status="failed"), "settled"),
        "failed_pre_call": (
            await _job_with_reservation(
                t, "provider_failed", error_code="not_submitted", status="failed"
            ),
            "released",
        ),
        "unknown": (
            await _job_with_reservation(t, "provider_unknown", status="outcome_unknown"),
            "reconciliation_required",
        ),
        "in_flight": (await _job_with_reservation(t, "provider_started"), "active"),
        "retained_failed": (
            await _job_with_reservation(
                t, "provider_failed", state="reconciliation_required", status="failed"
            ),
            "reconciliation_required",  # never auto-released
        ),
    }
    await _reconcile()
    got = {name: await _state(job) for name, (job, _) in cases.items()}
    assert got == {name: want for name, (_, want) in cases.items()}
    assert await _usage(t.organization_id) == (3, 3)  # one per consumed job
    # Repeated reconciliation changes nothing and never double-records usage.
    second = await _reconcile()
    assert {name: await _state(job) for name, (job, _) in cases.items()} == got
    assert await _usage(t.organization_id) == (3, 3)
    assert second["settled"] == second["released"] == second["retained"] == 0


@pytest.mark.asyncio
async def test_retained_reservations_cannot_starve_the_reconcile_batch(pg_scope):
    """Retained reservations of finished jobs never change again; they must not
    occupy the bounded batch forever and block reservations that can settle."""
    from aicmo.db.session import SessionLocal

    t = await pg_scope()
    stuck = [
        await _job_with_reservation(
            t, "provider_unknown", state="reconciliation_required", status="outcome_unknown"
        )
        for _ in range(5)
    ]
    late = await _job_with_reservation(t, "stored", status="succeeded")  # missed its inline settle
    for _ in range(3):  # every sweep, not only the first
        async with SessionLocal() as s:
            await rsv.reconcile_creative_reservations(s, batch=len(stuck))
    assert await _state(late) == "settled"
    assert {await _state(j) for j in stuck} == {"reconciliation_required"}  # left for an operator


@pytest.mark.asyncio
async def test_a_retained_reservation_with_a_returned_result_is_still_settled(pg_scope):
    t = await pg_scope()
    job = await _job_with_reservation(
        t, "stored", state="reconciliation_required", status="succeeded"
    )
    await _reconcile()
    assert await _state(job) == "settled" and await _usage(t.organization_id) == (1, 1)


@pytest.mark.asyncio
async def test_a_missing_gateway_job_leaves_nothing_to_reconcile(pg_scope):
    t = await pg_scope()
    job = await _job_with_reservation(t, "stored", status="succeeded")
    await _q("DELETE FROM creative_generation_job WHERE id = :j", j=job)
    assert await _state(job) is None  # CASCADE: a reservation never outlives its job
    await _reconcile()  # nothing to do, nothing raised
    assert await _usage(t.organization_id) == (0, 0)


@pytest.mark.asyncio
async def test_legacy_reservations_are_untouched_by_gateway_reconcile_and_still_settle(pg_scope):
    from aicmo.db.session import SessionLocal

    t = await pg_scope()
    legacy = uuid.uuid4()
    await _q(
        "INSERT INTO generation_jobs (id, organization_id, brand_id, created_by_user_id, kind, "
        "request_payload, status) VALUES (:j, :o, :b, :u, 'content', '{}'::jsonb, 'completed')",
        j=legacy,
        o=t.organization_id,
        b=t.brand_id,
        u=t.user_uuid,
    )
    await _q(
        "INSERT INTO quota_reservation (organization_id, brand_id, generation_job_id, usage_kind, "
        "quantity, period_start, state) VALUES (:o, :b, :j, 'generation', 1, now(), 'active')",
        o=t.organization_id,
        b=t.brand_id,
        j=legacy,
    )

    async def legacy_state():
        return (
            await _q("SELECT state FROM quota_reservation WHERE generation_job_id = :j", j=legacy)
        )[0][0]

    await _reconcile()
    assert await legacy_state() == "active"  # the gateway sweep never visits legacy rows
    async with SessionLocal() as s:
        await rsv.reconcile_reservations(s, batch=1000)
    assert await legacy_state() == "settled"  # legacy reconciliation unchanged


# =========================================================================
#  Tenant isolation and identity
# =========================================================================
@pytest.mark.asyncio
async def test_cannot_reserve_against_another_orgs_brand(http_env):
    a = await http_env.workspace("sec-a")
    b = await http_env.workspace("sec-b")
    _as_user(a.user_id)
    r = await _post(a, key=_key(), extra={"X-Brand-Id": str(b.brand_id)})
    assert r.status_code == 403, r.text
    assert await _reservations(a.org_id) == [] and await _reservations(b.org_id) == []
    assert http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_cannot_reserve_in_an_org_the_user_does_not_belong_to(http_env):
    a = await http_env.workspace("sec-c")
    b = await http_env.workspace("sec-d")
    _as_user(a.user_id)
    r = await _post(b, key=_key())  # b's org + brand headers, authenticated as a
    assert r.status_code == 403, r.text
    assert await _reservations(b.org_id) == [] and http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_a_forged_user_id_is_ignored(http_env):
    ws = await http_env.workspace("sec-u")
    victim = await http_env.member(ws, "owner")
    _as_user(ws.user_id)
    body = {**_BODY, "user_id": str(victim), "organization_id": str(uuid.uuid4())}
    r = await _post(ws, key=_key(), body=body, extra={"X-User-Id": str(victim)})
    assert r.status_code == 201, r.text
    (res,) = await _reservations(ws.org_id)
    assert res.user_id == ws.user_id  # attributed to the authenticated user only
    assert await _attempts_today(ws.org_id, victim) == 0


@pytest.mark.asyncio
async def test_a_same_key_payload_conflict_creates_no_reservation(http_env):
    ws = await http_env.workspace("idem-409")
    _as_user(ws.user_id)
    key = _key()
    assert (await _post(ws, key=key)).status_code == 201
    other = await _post(ws, key=key, body={**_BODY, "prompt": "a blue shoe"})
    assert other.status_code == 409, other.text  # existing conflict behaviour preserved
    assert len(await _reservations(ws.org_id)) == 1
    assert await _attempts_today(ws.org_id, ws.user_id) == 1
    assert http_env.calls["n"] == 1


# =========================================================================
#  Outcome → reservation decision table (single source of truth)
# =========================================================================
def _row(phase: str | None, code: str | None = None, status: str | None = None) -> dict:
    row: dict[str, Any] = {"model_id": MODEL_ID, "error_code": code}
    if phase is not None:
        row["phase"] = phase
    if status is not None:
        row["status"] = status
    return row


_SETTLE = (rsv.CREATIVE_SETTLE, "provider_returned_result")
_RETAIN = (rsv.CREATIVE_RETAIN, "provider_outcome_uncertain")
_UNDECIDED = (None, None)


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        (None, _UNDECIDED),
        ([], _UNDECIDED),
        (["not-a-row"], _UNDECIDED),
        ([_row("prepared")], _UNDECIDED),
        ([_row("provider_started")], _UNDECIDED),
        ([_row("stored")], _SETTLE),
        ([_row("storage_pending")], _SETTLE),
        ([_row("result_lost")], _SETTLE),
        ([_row("result_unusable")], _SETTLE),
        ([_row("provider_unknown")], _RETAIN),
        (
            [_row("provider_failed", "not_submitted")],
            (rsv.CREATIVE_RELEASE, "no_generation:not_submitted"),
        ),
        ([_row("provider_failed")], (rsv.CREATIVE_RELEASE, "no_generation:provider_failed")),
        (
            [
                _row("provider_failed", "rejected"),
                _row("provider_failed", "content_policy_violation"),
            ],
            (rsv.CREATIVE_RELEASE, "no_generation:content_policy_violation,rejected"),
        ),
        ([_row("provider_failed"), _row("provider_unknown")], _RETAIN),
        ([_row("provider_unknown"), _row("stored")], _SETTLE),
        ([_row("provider_failed"), _row("provider_started")], _UNDECIDED),
        ([_row(None, status="succeeded")], _SETTLE),
    ],
    ids=[
        "none",
        "empty",
        "garbage",
        "prepared",
        "in-flight",
        "stored",
        "storage-pending",
        "result-lost",
        "unusable",
        "unknown",
        "never-sent",
        "failed-no-code",
        "two-refusals",
        "failed+unknown",
        "unknown+stored",
        "failed+in-flight",
        "legacy-row",
    ],
)
def test_reservation_target_decision_table(results, expected):
    assert service.reservation_target(results) == expected


# =========================================================================
#  Database-level tenant isolation (FORCE RLS, non-superuser role)
# =========================================================================
@pytest_asyncio.fixture()
async def rls_gateway(pg_scope, monkeypatch):
    """Two orgs' gateway reservations under the REAL quota_reservation RLS policy,
    read through a NON-SUPERUSER role (the bootstrap role bypasses RLS)."""
    import os

    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from aicmo.db import rls as _rls
    from aicmo.db.session import SessionLocal

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)  # emulate DB_RLS_ENABLED=true
    a, b = await pg_scope(), await pg_scope()
    await _job_with_reservation(a, "stored", status="succeeded", state="settled")
    await _job_with_reservation(b, "stored", status="succeeded", state="settled")
    async with SessionLocal() as s:
        await s.execute(text(_rls.FUNCTIONS_SQL))
        await s.execute(text("ALTER TABLE quota_reservation ENABLE ROW LEVEL SECURITY"))
        await s.execute(text("ALTER TABLE quota_reservation FORCE ROW LEVEL SECURITY"))
        await s.execute(
            text(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rlsgw') "
                "THEN CREATE ROLE rlsgw LOGIN PASSWORD 'rlsgw' NOSUPERUSER; END IF; END $$"
            )
        )
        await s.execute(text("GRANT USAGE ON SCHEMA public TO rlsgw"))
        await s.execute(text("GRANT SELECT, INSERT ON quota_reservation TO rlsgw"))
        await s.execute(
            text(
                "GRANT EXECUTE ON FUNCTION app_current_org(), app_current_user(), "
                "app_rls_bypassed() TO rlsgw"
            )
        )
        await s.commit()
    # Swap the role structurally: CI's DSN carries no password (PGPASSWORD supplies
    # it), so a string replace on "aicmo:aicmo@" would silently connect as the
    # superuser and bypass RLS. The explicit password beats PGPASSWORD.
    probe = make_url(os.environ["TEST_DATABASE_URL"]).set(username="rlsgw", password="rlsgw")
    assert probe.username == "rlsgw"
    engine = create_async_engine(probe)
    try:
        yield {
            "a": a,
            "b": b,
            "rls": _rls,
            "Session": async_sessionmaker(bind=engine, expire_on_commit=False),
        }
    finally:
        await engine.dispose()
        async with SessionLocal() as s:
            await s.execute(text("ALTER TABLE quota_reservation NO FORCE ROW LEVEL SECURITY"))
            await s.execute(text("ALTER TABLE quota_reservation DISABLE ROW LEVEL SECURITY"))
            await s.execute(text("DROP OWNED BY rlsgw CASCADE"))
            await s.execute(text("DROP ROLE IF EXISTS rlsgw"))
            await s.commit()


@pytest.mark.asyncio
async def test_another_tenants_usage_is_invisible_even_when_named(rls_gateway):
    a, b, _rls = rls_gateway["a"], rls_gateway["b"], rls_gateway["rls"]
    async with rls_gateway["Session"]() as s:
        await _rls.set_org_context(s, organization_id=b.organization_id)
        start = await rsv._utc_day_start(s)
        # Even a query that explicitly names org A's user + org returns nothing.
        assert (
            await rsv.daily_image_attempts(
                s, organization_id=a.organization_id, user_id=a.user_uuid, day_start=start
            )
            == 0
        )
        assert (
            await rsv.daily_image_attempts(
                s, organization_id=b.organization_id, user_id=b.user_uuid, day_start=start
            )
            == 1
        )
        visible = (
            (await s.execute(text("SELECT DISTINCT organization_id FROM quota_reservation")))
            .scalars()
            .all()
        )
        assert visible == [b.organization_id]


@pytest.mark.asyncio
async def test_a_reservation_cannot_be_written_into_another_tenant(rls_gateway):
    from sqlalchemy.exc import DBAPIError

    a, b, _rls = rls_gateway["a"], rls_gateway["b"], rls_gateway["rls"]
    async with rls_gateway["Session"]() as s:
        await _rls.set_org_context(s, organization_id=b.organization_id)
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.execute(
                text(
                    "INSERT INTO quota_reservation (organization_id, brand_id, "
                    "creative_generation_job_id, user_id, usage_kind, quantity, period_start, "
                    "state) SELECT :o, :b, id, :u, 'image_generation', 1, now(), 'active' "
                    "FROM (SELECT gen_random_uuid() AS id) x"
                ),
                {"o": a.organization_id, "b": a.brand_id, "u": a.user_uuid},
            )
