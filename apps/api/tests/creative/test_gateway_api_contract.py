"""CS-4.1b.3 — gateway API contract: replay indicator, polling headers, error shapes.

Builds on the CS-4.1b.2 harness (real FastAPI app over ASGI + real PostgreSQL; only
the authenticated identity is injected — tenant resolution, membership, brand scope
and RBAC run for real). Every provider is mocked: no paid call is possible.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from starlette.requests import Request

from aicmo.modules.creative.gateway import router as gw_router
from aicmo.modules.creative.gateway import service
from aicmo.modules.creative.gateway.schemas import (
    GatewayErrorResponse,
    GenerationSubmitResponse,
    JobResponse,
)
from aicmo.tenancy.context import TenantContext
from tests.creative import test_gateway_idempotency_service as _harness
from tests.creative.test_gateway_idempotency_service import (
    _BODY,
    _URL,
    _as_user,
    _client,
    _count_jobs,
    _hdr,
    _key,
    _seed_keyed_job,
    _wire_provider,
)

# Reuse the CS-4.1b.2 pytest fixtures (pytest discovers them as module attributes).
http_env = _harness.http_env
_gateway_configured = _harness._gateway_configured  # autouse: OpenAI key + studio flag

SUBMIT_FIELDS = set(JobResponse.model_fields) | {"replayed"}


def _tenant_of(ws) -> TenantContext:
    return cast(
        TenantContext,
        SimpleNamespace(organization_id=ws.org_id, brand_id=ws.brand_id, user_id=str(ws.user_id)),
    )


def _poll_url(job_id: str | uuid.UUID) -> str:
    return f"{_URL}/{job_id}"


def _no_poll_headers(response) -> bool:
    return "location" not in response.headers and "retry-after" not in response.headers


# =========================================================================
#  Replay indicator
# =========================================================================
@pytest.mark.asyncio
async def test_new_keyed_job_is_not_replayed_and_advertises_no_polling(http_env):
    ws = await http_env.workspace("new")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
    assert r.status_code == 201, r.text
    assert set(r.json()) == SUBMIT_FIELDS
    assert r.json()["replayed"] is False
    assert _no_poll_headers(r)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected_code",
    [
        ("running", 202),
        ("succeeded", 200),
        ("partial", 200),
        ("failed", 200),
        ("outcome_unknown", 200),
        ("recovering", 200),  # storage/accounting still pending
    ],
)
async def test_every_replay_reports_replayed(http_env, status, expected_code):
    ws = await http_env.workspace(f"rp{status[:4]}")
    _as_user(ws.user_id)
    key = _key()
    job_id = await _seed_keyed_job(_tenant_of(ws), key, status=status)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
    assert r.status_code == expected_code, r.text
    body = r.json()
    assert body["replayed"] is True and body["id"] == str(job_id) and body["status"] == status
    assert set(body) == SUBMIT_FIELDS
    if status == "running":
        assert r.headers["location"] == _poll_url(job_id)
        assert r.headers["retry-after"] == str(gw_router.POLL_RETRY_AFTER_S)
    else:
        assert _no_poll_headers(r)  # a settled job is not advertised for polling
    assert http_env.calls["n"] == 0  # a replay never calls the provider


@pytest.mark.asyncio
async def test_replayed_reflects_the_request_not_the_job_state(http_env):
    """The same succeeded job is `replayed=false` to the request that created it and
    `replayed=true` to every later one — the flag is not derived from job state."""
    ws = await http_env.workspace("flag")
    _as_user(ws.user_id)
    key = _key()
    async with _client() as c:
        first = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        again = await c.post(_URL, headers=_hdr(ws, extra={"X-Idempotency-Key": key}), json=_BODY)
    assert (first.status_code, first.json()["replayed"]) == (201, False)
    assert (again.status_code, again.json()["replayed"]) == (200, True)
    assert first.json()["status"] == again.json()["status"] == "succeeded"
    assert first.json()["id"] == again.json()["id"]
    assert http_env.calls["n"] == 1


# =========================================================================
#  Polling headers
# =========================================================================
@pytest.mark.asyncio
async def test_location_resolves_to_the_existing_job(http_env):
    ws = await http_env.workspace("loc")
    _as_user(ws.user_id)
    key = _key()
    job_id = await _seed_keyed_job(_tenant_of(ws), key, status="running")
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        polled = await c.get(r.headers["location"], headers=_hdr(ws))
    assert r.status_code == 202
    assert polled.status_code == 200, polled.text
    assert polled.json()["id"] == str(job_id)
    assert set(polled.json()) == set(JobResponse.model_fields)  # GET contract unchanged
    assert "replayed" not in polled.json()


@pytest.mark.asyncio
async def test_polling_url_is_tenant_scoped(http_env):
    from aicmo.auth.dependencies import require_user
    from aicmo.main import app

    owner = await http_env.workspace("pollown")
    outsider = await http_env.workspace("pollout")
    key = _key()
    await _seed_keyed_job(_tenant_of(owner), key, status="running")
    async with _client() as c:
        _as_user(owner.user_id)
        r = await c.post(_URL, headers=_hdr(owner, extra={"Idempotency-Key": key}), json=_BODY)
        location = r.headers["location"]
        _as_user(outsider.user_id)
        other_tenant = await c.get(location, headers=_hdr(outsider))
        foreign_brand = await c.get(location, headers=_hdr(outsider, brand_id=owner.brand_id))
        app.dependency_overrides.pop(require_user, None)
        anonymous = await c.get(location, headers=_hdr(owner))
    assert other_tenant.status_code == 404  # indistinguishable from "no such job"
    assert foreign_brand.status_code in (403, 404)
    assert anonymous.status_code == 401
    for denied in (other_tenant, foreign_brand, anonymous):
        assert "image_url" not in denied.text and "running" not in denied.text


@pytest.mark.asyncio
async def test_running_replay_exposes_polling_headers_to_the_browser(http_env):
    """CS-4.1b.5.1 (F1): the web app is cross-origin, so the 202 polling headers are
    only readable by browser JS if CORS exposes them on this very response."""
    ws = await http_env.workspace("cors")
    _as_user(ws.user_id)
    key = _key()
    await _seed_keyed_job(_tenant_of(ws), key, status="running")
    origin = "http://localhost:3000"  # default API_CORS_ORIGINS
    async with _client() as c:
        r = await c.post(
            _URL, headers=_hdr(ws, extra={"Idempotency-Key": key, "Origin": origin}), json=_BODY
        )
    assert r.status_code == 202, r.text
    assert r.headers["access-control-allow-origin"] == origin
    exposed = {h.strip().lower() for h in r.headers["access-control-expose-headers"].split(",")}
    assert {"location", "retry-after"} <= exposed
    assert r.headers["location"] and r.headers["retry-after"] == str(gw_router.POLL_RETRY_AFTER_S)


def test_poll_path_honours_the_mount_prefix_and_root_path():
    from aicmo.main import app

    job_id = uuid.uuid4()
    plain = Request({"type": "http", "app": app, "root_path": "", "path": "/", "headers": []})
    proxied = Request(
        {"type": "http", "app": app, "root_path": "/edge", "path": "/", "headers": []}
    )
    assert gw_router._poll_path(plain, job_id) == f"/api/v1/creative/gateway/generations/{job_id}"
    assert (
        gw_router._poll_path(proxied, job_id)
        == f"/edge/api/v1/creative/gateway/generations/{job_id}"
    )


# =========================================================================
#  Response and error contract
# =========================================================================
@pytest.mark.asyncio
async def test_error_shapes_are_consistent_and_never_advertise_polling(http_env):
    ws = await http_env.workspace("errs")
    viewer = await http_env.member(ws, "viewer")
    key = _key()
    _as_user(ws.user_id)
    async with _client() as c:
        created = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        mismatch = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": _key(), "X-Idempotency-Key": _key()}),
            json=_BODY,
        )
        invalid = await c.post(
            _URL, headers=_hdr(ws, extra={"Idempotency-Key": "short"}), json=_BODY
        )
        reused = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": key}),
            json={**_BODY, "prompt": "a blue shoe"},
        )
        unsupported = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": _key()}),
            json={**_BODY, "aspect_ratio": "3:2"},
        )
        _as_user(viewer)
        forbidden = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
    assert created.status_code == 201
    for response, code in (
        (mismatch, "idempotency_key_mismatch"),
        (invalid, "idempotency_key_invalid"),
        (reused, "idempotency_key_reused"),
    ):
        GatewayErrorResponse.model_validate(response.json())  # {detail: str, code: str}
        assert set(response.json()) == {"detail", "code"} and response.json()["code"] == code
    assert (mismatch.status_code, invalid.status_code, reused.status_code) == (400, 400, 409)
    # Pre-existing shapes are preserved: a plain `{detail}` string.
    assert unsupported.status_code == 409 and set(unsupported.json()) == {"detail"}
    assert isinstance(unsupported.json()["detail"], str)
    assert forbidden.status_code == 403 and set(forbidden.json()) == {"detail"}
    for response in (mismatch, invalid, reused, unsupported, forbidden):
        assert _no_poll_headers(response)
        assert created.json()["id"] not in response.text  # no job disclosure
    assert http_env.calls["n"] == 1


@pytest.mark.asyncio
async def test_read_endpoints_keep_their_schema(http_env):
    ws = await http_env.workspace("reads")
    _as_user(ws.user_id)
    async with _client() as c:
        created = await c.post(
            _URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY
        )
        one = await c.get(_poll_url(created.json()["id"]), headers=_hdr(ws))
        history = await c.get(_URL, headers=_hdr(ws))
    assert set(one.json()) == set(JobResponse.model_fields)
    assert [set(item) for item in history.json()["items"]] == [set(JobResponse.model_fields)]


def test_openapi_documents_the_contract():
    from aicmo.main import app

    paths = app.openapi()["paths"]
    post = paths["/api/v1/creative/gateway/generations"]["post"]["responses"]
    submit_ref = "#/components/schemas/GenerationSubmitResponse"
    for code in ("200", "201", "202"):
        assert post[code]["content"]["application/json"]["schema"]["$ref"] == submit_ref
    assert set(post["202"]["headers"]) == {"Location", "Retry-After"}
    assert "headers" not in post["200"] and "headers" not in post["201"]
    assert post["400"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "GatewayErrorResponse"
    )
    get = paths["/api/v1/creative/gateway/generations/{job_id}"]["get"]["responses"]["200"]
    assert get["content"]["application/json"]["schema"]["$ref"].endswith("/JobResponse")
    assert set(GenerationSubmitResponse.model_fields) == SUBMIT_FIELDS


# =========================================================================
#  Concurrency regression (real PostgreSQL)
# =========================================================================
@pytest.mark.asyncio
async def test_concurrent_http_submissions_share_one_job_and_one_provider_call(
    http_env, monkeypatch
):
    """Every request passes the read-first lookup BEFORE anyone inserts, so they all
    reach `INSERT … ON CONFLICT` together through the real HTTP stack. Exactly one is
    `201 replayed=false`; every other one is a replay of that same job."""
    calls = _wire_provider(monkeypatch, delay=0.3)  # slow provider: replays see `running`
    ws = await http_env.workspace("race")
    _as_user(ws.user_id)
    key = _key()
    contenders = 5
    real_find = service._find_keyed_job
    state = {"prechecks": 0}
    everyone = asyncio.Event()

    async def widened_find(session, *, tenant, key):
        if state["prechecks"] < contenders:
            state["prechecks"] += 1
            if state["prechecks"] >= contenders:
                everyone.set()
            await asyncio.wait_for(everyone.wait(), timeout=10)
            return None
        return await real_find(session, tenant=tenant, key=key)

    monkeypatch.setattr(service, "_find_keyed_job", widened_find)
    async with _client() as c:
        responses = await asyncio.wait_for(
            asyncio.gather(
                *(
                    c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
                    for _ in range(contenders)
                )
            ),
            timeout=60,
        )
    created = [r for r in responses if r.status_code == 201]
    replays = [r for r in responses if r.status_code in (200, 202)]
    assert len(created) == 1 and len(replays) == contenders - 1, [r.status_code for r in responses]
    job_id = created[0].json()["id"]
    assert created[0].json()["replayed"] is False
    assert all(r.json()["replayed"] is True and r.json()["id"] == job_id for r in replays)
    for r in replays:
        if r.status_code == 202:
            assert r.headers["location"] == _poll_url(job_id)
            assert r.headers["retry-after"] == str(gw_router.POLL_RETRY_AFTER_S)
        else:
            assert _no_poll_headers(r)
    assert calls["n"] == 1  # one paid generation, total
    assert await _count_jobs(ws.org_id) == 1


# =========================================================================
#  CS-4.3.1 — abuse controls: POST-only per-IP limit, per-user limit, one model
#  per request. Real PostgreSQL limiter; fake provider (no paid call possible).
# =========================================================================
_USER_LIMIT = 3  # tests run with a small per-user limit; the default (10) is pinned below


@pytest.fixture()
def frozen_window(monkeypatch):
    """Pin the limiter's fixed window to one minute so a test can't straddle a
    window boundary, and stop the 1% opportunistic cleanup mid-test."""
    from datetime import UTC, datetime

    from aicmo.security import rate_limit as rl

    pinned = datetime.now(UTC).replace(second=0, microsecond=0)
    monkeypatch.setattr(rl, "_window_start", lambda _now: pinned)
    monkeypatch.setattr(rl, "_CLEANUP_PROBABILITY", 0.0)
    return pinned


@pytest.fixture()
def user_limit(monkeypatch):
    from aicmo.config import get_settings

    monkeypatch.setenv("GATEWAY_USER_GENERATION_RATE_LIMIT", str(_USER_LIMIT))
    get_settings.cache_clear()
    return _USER_LIMIT


async def _bucket(key: str) -> int:
    from sqlalchemy import text

    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        value = await s.scalar(
            text("SELECT COALESCE(SUM(count), 0) FROM rate_limit_buckets WHERE key = :k"),
            {"k": key},
        )
    return int(value or 0)


def _ip_key(ip: str) -> str:
    from aicmo.middleware import rate_limit as mw

    return mw._bucket_key("gen", ip)


def _user_key(user_id: uuid.UUID) -> str:
    from aicmo.modules.creative.gateway import user_rate_limit

    return user_rate_limit.bucket_key(user_id)


def _assert_rate_limited(r, scope: str) -> None:
    assert r.status_code == 429, r.text
    assert r.headers["retry-after"] == "60"
    assert r.json() == {"detail": "Too many requests. Try again in a minute.", "scope": scope}


def test_default_per_user_limit_is_ten():
    from aicmo.config import Settings

    assert Settings.model_fields["gateway_user_generation_rate_limit"].default == 10


@pytest.mark.asyncio
async def test_gateway_post_is_limited_at_60_per_ip_and_counts_before_validation(
    http_env, frozen_window
):
    ws = await http_env.workspace("ip")
    _as_user(ws.user_id)
    ip = _harness._unique_ip()
    async with _client(ip) as c:
        for _ in range(60):  # invalid bodies: counted by the middleware, no work done
            assert (await c.post(_URL, headers=_hdr(ws), json={})).status_code == 422
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
    _assert_rate_limited(r, "gen")
    assert await _bucket(_ip_key(ip)) == 61
    assert http_env.calls["n"] == 0 and await _count_jobs(ws.org_id) == 0


@pytest.mark.asyncio
async def test_gateway_polling_and_history_do_not_consume_the_generation_bucket(
    http_env, frozen_window
):
    ws = await http_env.workspace("poll")
    _as_user(ws.user_id)
    ip = _harness._unique_ip()
    async with _client(ip) as c:
        created = await c.post(
            _URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY
        )
        assert created.status_code == 201, created.text
        job_id = created.json()["id"]
        for _ in range(70):  # more than the gen limit, all GETs
            assert (await c.get(f"{_URL}/{job_id}", headers=_hdr(ws))).status_code == 200
            assert (await c.get(_URL, headers=_hdr(ws))).status_code == 200
        # The recover POST never calls the provider and stays "general" too.
        assert (await c.post(f"{_URL}/{job_id}/recover", headers=_hdr(ws))).status_code == 200
    from aicmo.middleware import rate_limit as mw

    assert await _bucket(_ip_key(ip)) == 1  # only the generation POST
    assert await _bucket(mw._bucket_key("general", ip)) == 141  # 140 GETs + the recover POST


@pytest.mark.asyncio
async def test_the_ip_limit_is_shared_across_api_processes(http_env):
    """The bucket lives in PostgreSQL: a separate OS process consuming it is seen here."""
    import os
    import subprocess
    import sys
    from datetime import UTC, datetime

    ws = await http_env.workspace("proc")
    _as_user(ws.user_id)
    ip = _harness._unique_ip()
    code = (
        "import asyncio\n"
        "from aicmo.db.session import SessionLocal\n"
        "from aicmo.middleware.rate_limit import _bucket_key\n"
        "from aicmo.security import rate_limit\n"
        "async def main():\n"
        f"    key = _bucket_key('gen', {ip!r})\n"
        "    for _ in range(60):\n"
        "        async with SessionLocal() as s:\n"
        "            await rate_limit.consume(s, key=key, limit=10_000)\n"
        "asyncio.run(main())\n"
    )
    for _attempt in range(3):  # retry only if a minute boundary fell inside the test
        minute = datetime.now(UTC).replace(second=0, microsecond=0)
        # An attempt that straddles a minute boundary lands in a fresh window and may
        # legitimately reach the (fake) provider, so judge only the final attempt.
        calls_before = http_env.calls["n"]
        subprocess.run([sys.executable, "-c", code], check=True, env=dict(os.environ), timeout=120)
        async with _client(ip) as c:
            r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
        if datetime.now(UTC).replace(second=0, microsecond=0) == minute:
            break
    _assert_rate_limited(r, "gen")
    assert http_env.calls["n"] == calls_before  # the limited request never reached the provider


@pytest.mark.asyncio
async def test_per_user_limit_holds_across_ips(http_env, frozen_window, user_limit):
    ws = await http_env.workspace("u-ip")
    _as_user(ws.user_id)
    for _ in range(user_limit):
        async with _client() as c:  # a fresh IP per request
            r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
        assert r.status_code == 201, r.text
    async with _client() as c:  # yet another IP does not reset the user's bucket
        r = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": _key(), "X-Forwarded-For": "1.2.3.4"}),
            json=_BODY,
        )
    _assert_rate_limited(r, "gen_user")
    # The rejected request left nothing behind and called nothing.
    assert await _count_jobs(ws.org_id) == user_limit
    assert http_env.calls["n"] == user_limit
    assert await _bucket(_user_key(ws.user_id)) == user_limit + 1


@pytest.mark.asyncio
async def test_per_user_limit_is_per_user_within_an_org(http_env, frozen_window, user_limit):
    ws = await http_env.workspace("u-org")
    other = await http_env.member(ws, "owner")
    _as_user(ws.user_id)
    async with _client() as c:
        for _ in range(user_limit):
            assert (
                await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
            ).status_code == 201
        _assert_rate_limited(
            await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY),
            "gen_user",
        )
    _as_user(other)  # a different member of the same org/brand is unaffected
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
    assert r.status_code == 201, r.text


@pytest.mark.asyncio
async def test_per_user_limit_is_shared_across_the_users_organizations(
    http_env, frozen_window, user_limit
):
    ws1 = await http_env.workspace("u-a")
    ws2 = await http_env.workspace("u-b", user_id=ws1.user_id)  # same user, another org
    assert ws1.org_id != ws2.org_id
    _as_user(ws1.user_id)
    async with _client() as c:
        for _ in range(user_limit):
            assert (
                await c.post(_URL, headers=_hdr(ws1, extra={"Idempotency-Key": _key()}), json=_BODY)
            ).status_code == 201
        r = await c.post(_URL, headers=_hdr(ws2, extra={"Idempotency-Key": _key()}), json=_BODY)
    _assert_rate_limited(r, "gen_user")
    assert await _count_jobs(ws2.org_id) == 0


@pytest.mark.asyncio
async def test_one_users_limit_never_affects_another_tenant(http_env, frozen_window, user_limit):
    a = await http_env.workspace("t-a")
    b = await http_env.workspace("t-b")
    _as_user(a.user_id)
    async with _client() as c:
        for _ in range(user_limit + 1):
            await c.post(_URL, headers=_hdr(a, extra={"Idempotency-Key": _key()}), json=_BODY)
    _as_user(b.user_id)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(b, extra={"Idempotency-Key": _key()}), json=_BODY)
    assert r.status_code == 201, r.text
    assert await _bucket(_user_key(b.user_id)) == 1


@pytest.mark.asyncio
async def test_idempotent_replays_are_not_charged_to_the_user(http_env, frozen_window, user_limit):
    ws = await http_env.workspace("replay")
    _as_user(ws.user_id)
    key = _key()
    async with _client() as c:
        statuses = [
            (
                await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
            ).status_code
            for _ in range(user_limit + 5)
        ]
    assert statuses[0] == 201 and set(statuses[1:]) <= {200, 202}
    assert await _bucket(_user_key(ws.user_id)) == 1
    assert http_env.calls["n"] == 1 and await _count_jobs(ws.org_id) == 1


@pytest.mark.asyncio
async def test_concurrent_new_requests_cannot_exceed_the_user_limit(
    http_env, frozen_window, user_limit
):
    ws = await http_env.workspace("race")
    _as_user(ws.user_id)
    async with _client() as c:
        responses = await asyncio.gather(
            *(
                c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
                for _ in range(user_limit + 5)
            )
        )
    codes = sorted(r.status_code for r in responses)
    assert codes.count(201) == user_limit and codes.count(429) == 5, codes
    assert http_env.calls["n"] == user_limit
    assert await _count_jobs(ws.org_id) == user_limit


@pytest.mark.asyncio
async def test_concurrent_same_key_requests_are_charged_once(http_env, frozen_window, user_limit):
    ws = await http_env.workspace("race-key")
    _as_user(ws.user_id)
    key = _key()
    async with _client() as c:
        responses = await asyncio.gather(
            *(
                c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
                for _ in range(user_limit + 5)
            )
        )
    codes = [r.status_code for r in responses]
    assert codes.count(201) == 1 and 429 not in codes, codes
    assert await _bucket(_user_key(ws.user_id)) == 1
    assert http_env.calls["n"] == 1 and await _count_jobs(ws.org_id) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["db_error", "unexpected_http_error"])
async def test_the_user_limiter_fails_closed(http_env, frozen_window, monkeypatch, failure):
    from fastapi import HTTPException
    from sqlalchemy.exc import OperationalError

    from aicmo.modules.creative.gateway import user_rate_limit

    # Break ONLY the per-user limiter's dependencies (the middleware keeps its own).
    if failure == "db_error":

        class _Unreachable:
            async def __aenter__(self):
                raise OperationalError("SELECT 1", {}, Exception("connection refused"))

            async def __aexit__(self, *_exc):
                return False

        monkeypatch.setattr(user_rate_limit, "SessionLocal", lambda: _Unreachable())
    else:

        async def broken(*_a, **_k):
            raise HTTPException(500, "boom")

        monkeypatch.setattr(user_rate_limit, "rate_limit", SimpleNamespace(consume=broken))
    ws = await http_env.workspace("closed")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": _key()}), json=_BODY)
    assert r.status_code == 503, r.text
    assert r.json() == {
        "detail": "Image generation is temporarily unavailable. Please try again shortly."
    }
    assert http_env.calls["n"] == 0 and await _count_jobs(ws.org_id) == 0


@pytest.mark.asyncio
async def test_keyless_requests_are_limited_too(http_env, frozen_window, user_limit):
    ws = await http_env.workspace("keyless")
    _as_user(ws.user_id)
    async with _client() as c:
        codes = [
            (await c.post(_URL, headers=_hdr(ws), json=_BODY)).status_code
            for _ in range(user_limit + 1)
        ]
    assert codes == [201] * user_limit + [429]
    assert http_env.calls["n"] == user_limit and await _count_jobs(ws.org_id) == user_limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_ids",
    [["gpt-image-2.6-sunburst", "test-image"], ["gpt-image-2.6-sunburst"] * 2, []],
    ids=["two-models", "duplicate", "empty"],
)
async def test_unsafe_model_lists_are_rejected_before_any_work(http_env, frozen_window, model_ids):
    ws = await http_env.workspace("models")
    _as_user(ws.user_id)
    key = _key()
    async with _client() as c:
        r = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": key}),
            json={**_BODY, "mode": "compare", "model_ids": model_ids},
        )
        assert r.status_code == 422, r.text
        # The same key then works normally: the rejected request left no state behind.
        ok = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
    assert ok.status_code == 201, ok.text
    assert http_env.calls["n"] == 1 and await _count_jobs(ws.org_id) == 1
    assert await _bucket(_user_key(ws.user_id)) == 1  # the 422 was not charged


@pytest.mark.asyncio
async def test_compare_that_would_run_two_paid_models_is_rejected(
    http_env, frozen_window, monkeypatch
):
    from aicmo.modules.creative.gateway import registry

    real = registry.catalog()[0]
    second = type(real)(**{**real.__dict__, "model_id": "test-image", "display_name": "Test"})
    monkeypatch.setattr(registry, "catalog", lambda: [real, second])
    ws = await http_env.workspace("cmp2")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": _key()}),
            json={**_BODY, "mode": "compare", "model_ids": None},
        )
    assert r.status_code == 409, r.text
    assert "Compare would run 2 models" in r.json()["detail"]
    assert http_env.calls["n"] == 0 and await _count_jobs(ws.org_id) == 0
    assert await _bucket(_user_key(ws.user_id)) == 0


@pytest.mark.asyncio
async def test_compare_with_the_single_verified_model_still_runs_one(http_env, frozen_window):
    ws = await http_env.workspace("cmp1")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": _key()}),
            json={**_BODY, "mode": "compare", "model_ids": None},
        )
    assert r.status_code == 201, r.text
    assert len(r.json()["results"]) == 1
    assert "Only one verified model is configured" in r.json()["explanation"]
    assert http_env.calls["n"] == 1
