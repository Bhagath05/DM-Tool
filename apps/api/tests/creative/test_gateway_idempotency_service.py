"""CS-4.1b.2 — gateway request idempotency: keys, fingerprints, atomic create-or-replay.

Three layers, every provider mocked (no paid call is possible from this file):

* pure unit tests — header resolution and the v1 request fingerprint;
* real-PostgreSQL service tests — the unique index as the arbiter: one job per key
  under real concurrency, protected terminal/unknown/recovering states, no second
  provider call, tenant scoping;
* real-HTTP tests — the full FastAPI app over ASGI against real PostgreSQL with only
  the authenticated identity injected (``dependency_overrides[require_user]``); tenant
  resolution, membership, brand scope and RBAC all run for real.
"""

from __future__ import annotations

import asyncio
import hashlib
import unicodedata
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.config import get_settings
from aicmo.modules.creative.gateway import idempotency as idem
from aicmo.modules.creative.gateway import service
from aicmo.modules.creative.gateway.executor import GenerationOutput
from aicmo.modules.creative.gateway.models import CreativeGenerationJob
from aicmo.modules.creative.storage.base import StorageRef
from aicmo.tenancy.context import TenantContext

MODEL_ID = "gpt-image-2.6-sunburst"
PAYLOAD: dict[str, Any] = {
    "task": "image.generate",
    "mode": "auto",
    "prompt": "a red shoe",
    "model_ids": None,
    "aspect_ratio": "1:1",
    "resolution": "standard",
}


@pytest.fixture(autouse=True)
def _gateway_configured(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("STUDIO_ENABLED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _key() -> str:
    return str(uuid.uuid4())


def _fp(**overrides: Any) -> str:
    return idem.request_fingerprint(**{**PAYLOAD, **overrides})


# =========================================================================
#  Key handling (unit)
# =========================================================================
class TestKeyResolution:
    def test_primary_header_only(self):
        key = _key()
        assert idem.resolve_idempotency_key([key], []) == key

    def test_compat_header_only(self):
        key = _key()
        assert idem.resolve_idempotency_key([], [key]) == key

    def test_both_headers_identical(self):
        key = _key()
        assert idem.resolve_idempotency_key([key], [key]) == key

    def test_both_headers_different_is_rejected(self):
        with pytest.raises(idem.IdempotencyKeyError) as caught:
            idem.resolve_idempotency_key([_key()], [_key()])
        assert caught.value.code == "idempotency_key_mismatch"

    def test_repeated_header_lines_must_agree(self):
        key = _key()
        assert idem.resolve_idempotency_key([key, key], []) == key
        with pytest.raises(idem.IdempotencyKeyError):
            idem.resolve_idempotency_key([key, _key()], [])

    def test_missing_key_means_keyless(self):
        assert idem.resolve_idempotency_key([], []) is None

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "short-key",
            "x" * 15,
            "has space in it 1234",
            "comma,separated,key,1234",
            " " + "a" * 20,
            "a" * 20 + " ",
            "ünïcode-key-12345678",
            "x" * 101,
        ],
    )
    def test_invalid_keys_are_rejected(self, bad):
        with pytest.raises(idem.IdempotencyKeyError) as caught:
            idem.resolve_idempotency_key([bad], [])
        assert caught.value.code == "idempotency_key_invalid"

    def test_length_bounds_match_the_column_and_never_truncate(self):
        assert idem.KEY_MAX_LENGTH == 100  # creative_generation_job.idempotency_key
        assert idem.resolve_idempotency_key(["a" * 100], []) == "a" * 100
        assert idem.resolve_idempotency_key(["a" * 16], []) == "a" * 16
        with pytest.raises(idem.IdempotencyKeyError):  # 101 is rejected, not cut to 100
            idem.resolve_idempotency_key(["a" * 101], [])


# =========================================================================
#  Fingerprinting (unit)
# =========================================================================
class TestFingerprint:
    def test_identical_requests_match(self):
        assert _fp() == _fp()

    def test_version_is_explicit_and_fits_the_column(self):
        value = _fp()
        version, digest = value.split(":", 1)
        assert version == idem.FINGERPRINT_VERSION == "v1"
        assert len(digest) == 64 and int(digest, 16) >= 0
        assert len(value) <= 128

    @pytest.mark.parametrize(
        "change",
        [
            {"prompt": "a blue shoe"},
            {"prompt": "A red shoe"},  # case is what the provider receives
            {"prompt": "a  red shoe"},  # inner whitespace too
            {"aspect_ratio": "16:9"},
            {"resolution": "hd"},
            {"mode": "compare"},
            {"mode": "manual", "model_ids": [MODEL_ID]},
            {"task": "video.generate"},
        ],
    )
    def test_materially_different_requests_differ(self, change):
        assert _fp(**change) != _fp()

    def test_manual_model_choice_matters(self):
        assert _fp(mode="manual", model_ids=["a"]) != _fp(mode="manual", model_ids=["b"])

    def test_compare_set_is_order_and_duplicate_insensitive(self):
        assert _fp(mode="compare", model_ids=["b", "a", "a"]) == _fp(
            mode="compare", model_ids=["a", "b"]
        )
        assert _fp(mode="compare", model_ids=[]) == _fp(mode="compare", model_ids=None)

    def test_auto_ignores_model_ids_like_selection_does(self):
        assert _fp(mode="auto", model_ids=["anything"]) == _fp(mode="auto", model_ids=None)

    def test_omitted_equals_explicit_defaults(self):
        assert _fp(aspect_ratio=None) == _fp(aspect_ratio="1:1")
        assert _fp(resolution=None) == _fp(resolution="standard")

    def test_prompt_normalisation(self):
        decomposed = unicodedata.normalize("NFD", "café shoe")
        assert _fp(prompt=decomposed) == _fp(prompt="café shoe")
        assert _fp(prompt="  a red shoe\r\n") == _fp()
        assert _fp(prompt="line one\r\nline two") == _fp(prompt="line one\nline two")

    def test_matches_the_repo_canonical_json_convention(self):
        import json

        canonical = {"v": "v1", **idem.canonical_request(**PAYLOAD)}
        blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
        assert _fp() == "v1:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def test_stored_request_never_contains_the_prompt(self):
        stored = idem.stored_request(**PAYLOAD)
        assert "prompt" not in stored and "a red shoe" not in str(stored)
        assert stored["fingerprint_version"] == "v1"


@pytest.mark.asyncio
async def test_vanished_winner_is_retried_a_bounded_number_of_times(monkeypatch):
    """If the conflicting row disappears before it can be read, the claim is retried
    — bounded — and the provider is never called."""
    inserts = {"n": 0}
    from tests.creative import reservation_fakes

    reservation_fakes.install(monkeypatch, service)  # fake session: no SQL

    async def never_found(session, *, tenant, key):
        return None

    async def always_conflicts(session, **kwargs):
        inserts["n"] += 1
        return False

    async def forbidden(*_a, **_k):
        raise AssertionError("provider must not be called")

    monkeypatch.setattr(service, "_find_keyed_job", never_found)
    monkeypatch.setattr(service, "_insert_keyed_job", always_conflicts)
    monkeypatch.setattr(service, "generate_image", forbidden)
    session = SimpleNamespace(commit=_async_noop)
    tenant = SimpleNamespace(
        organization_id=uuid.uuid4(), brand_id=uuid.uuid4(), user_id="u", user_uuid=None
    )
    with pytest.raises(RuntimeError, match="could not be resolved"):
        await service.submit_generation(
            cast(AsyncSession, session),
            tenant=cast(TenantContext, tenant),
            idempotency_key=_key(),
            **PAYLOAD,
        )
    assert inserts["n"] == service._CLAIM_ATTEMPTS


async def _async_noop() -> None:
    return None


# =========================================================================
#  Real PostgreSQL — service level
# =========================================================================
def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


class MemStorage:
    name = "local"

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, *, key: str, data: bytes, content_type: str) -> StorageRef:
        self.objects[key] = data
        return StorageRef(backend="local", key=key)

    def signed_url(self, ref: StorageRef, *, expires_s: int = 3600) -> str:
        return f"/api/v1/media/creative?key={ref.key}&exp=1&sig=test"

    def delete(self, ref: StorageRef) -> None:
        self.objects.pop(ref.key, None)


def _wire_provider(monkeypatch, *, delay: float = 0.05) -> dict[str, int]:
    calls = {"n": 0}

    async def fake_generate(model, *, prompt, aspect_ratio, resolution):
        calls["n"] += 1
        await asyncio.sleep(delay)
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

    storage = MemStorage()
    monkeypatch.setattr(service, "generate_image", fake_generate)
    monkeypatch.setattr(service, "get_storage_backend", lambda: storage)
    return calls


@pytest_asyncio.fixture()
async def pg_scope():
    """Factory for (org, brand, user) scopes seeded with plain SQL; cleaned up after."""
    from aicmo.db.session import SessionLocal

    made: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def make(org: uuid.UUID | None = None) -> TenantContext:
        tag = uuid.uuid4().hex[:8]
        user, brand = uuid.uuid4(), uuid.uuid4()
        async with SessionLocal() as s:
            await s.execute(
                text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"},
            )
            if org is None:
                org = uuid.uuid4()
                await s.execute(
                    text(
                        "INSERT INTO organizations (id, slug, name, owner_user_id) "
                        "VALUES (:i,:s,'O',:o)"
                    ),
                    {"i": org, "s": f"o{tag}", "o": user},
                )
            await s.execute(
                text(
                    "INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                    "VALUES (:i,:o,:s,'B',:u)"
                ),
                {"i": brand, "o": org, "s": f"b{tag}", "u": user},
            )
            await s.commit()
        made.append((org, user))
        return cast(
            TenantContext,
            SimpleNamespace(
                organization_id=org,
                brand_id=brand,
                user_id=f"user-{tag}",
                user_uuid=user,
            ),
        )

    yield make
    async with SessionLocal() as s:
        orgs = list({o for o, _ in made})
        users = [u for _, u in made]
        await s.execute(
            text("DELETE FROM ai_audit_events WHERE organization_id = ANY(:o)"), {"o": orgs}
        )
        await s.execute(
            text("DELETE FROM creative_generation_job WHERE organization_id = ANY(:o)"), {"o": orgs}
        )
        await s.execute(text("DELETE FROM brands WHERE organization_id = ANY(:o)"), {"o": orgs})
        await s.execute(text("DELETE FROM organizations WHERE id = ANY(:o)"), {"o": orgs})
        await s.execute(text("DELETE FROM users WHERE id = ANY(:u)"), {"u": users})
        await s.commit()


async def _submit(
    tenant: TenantContext, key: str | None, **overrides: Any
) -> service.GenerationSubmission:
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        return await service.submit_generation(
            s, tenant=tenant, idempotency_key=key, **{**PAYLOAD, **overrides}
        )


async def _jobs(tenant: TenantContext, key: str | None = None) -> list[CreativeGenerationJob]:
    from sqlalchemy import select

    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        stmt = select(CreativeGenerationJob).where(
            CreativeGenerationJob.organization_id == tenant.organization_id,
            CreativeGenerationJob.brand_id == tenant.brand_id,
        )
        if key is not None:
            stmt = stmt.where(CreativeGenerationJob.idempotency_key == key)
        return list((await s.execute(stmt)).scalars().all())


_STATE_ROWS = {
    "running": ("provider_started", "running"),
    "recovering": ("storage_pending", "pending"),
    "succeeded": ("stored", "succeeded"),
    "partial": ("stored", "succeeded"),
    "failed": ("provider_failed", "failed"),
    "outcome_unknown": ("provider_unknown", "unknown"),
}


async def _seed_keyed_job(
    tenant: TenantContext, key: str, *, status: str, user_id: str | None = None, **overrides: Any
) -> uuid.UUID:
    from aicmo.db.session import SessionLocal

    payload = {**PAYLOAD, **overrides}
    phase, public = _STATE_ROWS[status]
    job_id = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(
            CreativeGenerationJob(
                id=job_id,
                organization_id=tenant.organization_id,
                brand_id=tenant.brand_id,
                user_id=user_id or tenant.user_id,
                mode=payload["mode"],
                task=payload["task"],
                status=status,
                prompt=payload["prompt"],
                params={},
                explanation="seeded",
                results=[
                    {"model_id": MODEL_ID, "provider": "openai", "status": public, "phase": phase}
                ],
                attempt_count=1,
                idempotency_key=key,
                request_fingerprint=idem.request_fingerprint(**payload),
            )
        )
        await s.commit()
    return job_id


@requires_pg
@pytest.mark.asyncio
async def test_pg_new_key_creates_one_job_and_runs_once(monkeypatch, pg_scope):
    calls = _wire_provider(monkeypatch)
    tenant = await pg_scope()
    key = _key()
    result = await _submit(tenant, key)
    assert result.replayed is False and result.job.status == "succeeded"
    assert calls["n"] == 1
    [row] = await _jobs(tenant, key)
    assert row.id == result.job.id
    assert row.request_fingerprint == _fp() and row.user_id == tenant.user_id
    assert row.params["request"] == idem.stored_request(**PAYLOAD)
    assert "a red shoe" not in str(row.params["request"])


@requires_pg
@pytest.mark.asyncio
async def test_pg_repeats_never_create_a_job_or_call_the_provider_again(monkeypatch, pg_scope):
    from aicmo.db.session import SessionLocal

    calls = _wire_provider(monkeypatch)
    tenant = await pg_scope()
    key = _key()
    first = await _submit(tenant, key)
    for _ in range(3):
        again = await _submit(tenant, key)
        assert again.replayed is True and again.job.id == first.job.id
        assert again.job.status == "succeeded"
    assert calls["n"] == 1
    assert len(await _jobs(tenant, key)) == 1
    async with SessionLocal() as s:
        audits = (
            await s.execute(
                text("SELECT count(*) FROM ai_audit_events WHERE asset_id = :j"),
                {"j": first.job.id},
            )
        ).scalar_one()
    assert audits == 1  # replays write nothing


@requires_pg
@pytest.mark.asyncio
async def test_pg_different_keys_create_different_jobs(monkeypatch, pg_scope):
    calls = _wire_provider(monkeypatch)
    tenant = await pg_scope()
    a, b = await _submit(tenant, _key()), await _submit(tenant, _key())
    assert a.job.id != b.job.id and calls["n"] == 2


@requires_pg
@pytest.mark.asyncio
async def test_pg_same_key_different_payload_conflicts(monkeypatch, pg_scope):
    calls = _wire_provider(monkeypatch)
    tenant = await pg_scope()
    key = _key()
    await _submit(tenant, key)
    with pytest.raises(service.IdempotencyConflictError) as caught:
        await _submit(tenant, key, prompt="a blue shoe")
    assert str(caught.value) == service._CONFLICT_MESSAGE  # carries no job details
    assert calls["n"] == 1 and len(await _jobs(tenant, key)) == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_same_key_from_another_user_in_the_brand_conflicts(monkeypatch, pg_scope):
    calls = _wire_provider(monkeypatch)
    owner = await pg_scope()
    key = _key()
    await _submit(owner, key)
    intruder = cast(
        TenantContext,
        SimpleNamespace(
            organization_id=owner.organization_id,
            brand_id=owner.brand_id,
            user_id="someone-else",
            user_uuid=owner.user_uuid,
        ),
    )
    with pytest.raises(service.IdempotencyConflictError):
        await _submit(intruder, key)  # identical payload — still refused
    assert calls["n"] == 1


@requires_pg
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["running", "recovering", "succeeded", "partial", "failed", "outcome_unknown"]
)
async def test_pg_every_existing_state_is_replayed_never_re_executed(monkeypatch, pg_scope, status):
    calls = _wire_provider(monkeypatch)
    tenant = await pg_scope()
    key = _key()
    job_id = await _seed_keyed_job(tenant, key, status=status)
    replay = await _submit(tenant, key)
    assert replay.replayed is True and replay.job.id == job_id
    assert replay.job.status == status  # returned as-is: not restarted, not "fixed"
    with pytest.raises(service.IdempotencyConflictError):
        await _submit(tenant, key, aspect_ratio="16:9")
    assert calls["n"] == 0 and len(await _jobs(tenant, key)) == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_key_is_scoped_to_organization_and_brand(monkeypatch, pg_scope):
    calls = _wire_provider(monkeypatch)
    org_a = await pg_scope()
    org_b = await pg_scope()
    same_org_other_brand = await pg_scope(org=org_a.organization_id)
    key = _key()
    a = await _submit(org_a, key)
    b = await _submit(org_b, key)
    c = await _submit(same_org_other_brand, key)
    assert not b.replayed and not c.replayed
    assert len({a.job.id, b.job.id, c.job.id}) == 3  # nobody sees another scope's job
    assert calls["n"] == 3


@requires_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("contenders", [2, 6])
async def test_pg_concurrent_submissions_create_exactly_one_job(monkeypatch, pg_scope, contenders):
    """Every contender passes the read-first lookup BEFORE anyone inserts (race
    widener), so they all reach `INSERT … ON CONFLICT` together: the unique index
    alone decides. Exactly one creates and runs the job; every other one waits for
    the winner's commit, loses, and is handed the winner's job."""
    calls = _wire_provider(monkeypatch, delay=0.3)
    tenant = await pg_scope()
    key = _key()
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
    results = await asyncio.wait_for(
        asyncio.gather(*(_submit(tenant, key) for _ in range(contenders))), timeout=30
    )
    created = [r for r in results if not r.replayed]
    replayed = [r for r in results if r.replayed]
    assert len(created) == 1 and len(replayed) == contenders - 1
    assert {r.job.id for r in results} == {created[0].job.id}  # losers got the winner's job
    assert calls["n"] == 1  # one paid call, total
    assert len(await _jobs(tenant, key)) == 1
    assert all(r.job.status in ("running", "succeeded") for r in replayed)


@requires_pg
@pytest.mark.asyncio
async def test_pg_keyless_requests_keep_existing_behaviour(monkeypatch, pg_scope):
    calls = _wire_provider(monkeypatch)
    tenant = await pg_scope()
    a = await _submit(tenant, None)
    b = await _submit(tenant, None)
    assert not a.replayed and not b.replayed and a.job.id != b.job.id and calls["n"] == 2
    rows = await _jobs(tenant)
    assert {r.idempotency_key for r in rows} == {None}
    assert {r.request_fingerprint for r in rows} == {None}
    assert all("request" not in r.params for r in rows)


# =========================================================================
#  Real HTTP — full app, real tenant resolution + RBAC
# =========================================================================
@dataclass
class _Workspace:
    user_id: uuid.UUID
    org_id: uuid.UUID
    brand_id: uuid.UUID


def _unique_ip() -> str:
    b = uuid.uuid4().bytes
    return f"10.{b[0]}.{b[1]}.{b[2] or 1}"


def _client(ip: str | None = None) -> httpx.AsyncClient:
    """CS-4.3.1: each client gets its own address (unless pinned), so tests never
    share the per-IP rate-limit bucket the gateway POST now counts against."""
    from aicmo.main import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, raise_app_exceptions=False, client=(ip or _unique_ip(), 50000)
        ),
        base_url="https://testserver",
        headers={"origin": "https://dm-tool-web.vercel.app"},
    )


def _as_user(user_id: uuid.UUID) -> None:
    from aicmo.auth.dependencies import AuthContext, require_user
    from aicmo.main import app

    app.dependency_overrides[require_user] = lambda: AuthContext(
        user_id=str(user_id), user_uuid=user_id
    )


def _hdr(
    ws: _Workspace, *, brand_id: uuid.UUID | None = None, extra: dict[str, str] | None = None
) -> dict[str, str]:
    return {
        "X-Organization-Id": str(ws.org_id),
        "X-Brand-Id": str(brand_id or ws.brand_id),
        **(extra or {}),
    }


_BODY = {
    "mode": "auto",
    "task": "image.generate",
    "prompt": "a red shoe",
    "aspect_ratio": "1:1",
    "resolution": "standard",
}
_URL = "/api/v1/creative/gateway/generations"


@pytest_asyncio.fixture()
async def http_env(monkeypatch):
    if not _pg_reachable():
        pytest.skip("needs real Postgres")
    import aicmo.main  # noqa: F401
    from aicmo.auth.dependencies import require_user
    from aicmo.db.session import SessionLocal
    from aicmo.main import app
    from aicmo.modules.creative.gateway import router as gw_router
    from aicmo.modules.orgs import service as orgs_service
    from aicmo.modules.orgs.models import MemberRole, OrganizationMember
    from aicmo.modules.orgs.schemas import OnboardingWorkspacePayload
    from aicmo.modules.users.models import User

    calls = _wire_provider(monkeypatch)
    monkeypatch.setattr(gw_router, "get_storage_backend", lambda: MemStorage())
    orgs: list[uuid.UUID] = []
    users: list[uuid.UUID] = []

    async def workspace(tag: str, *, user_id: uuid.UUID | None = None) -> _Workspace:
        async with SessionLocal() as s:
            if user_id is not None:  # a further workspace for an existing user
                user = await s.get(User, user_id)
                assert user is not None
            else:
                user = User(
                    id=uuid.uuid4(), email=f"{tag}-{uuid.uuid4().hex[:6]}@t.local", status="active"
                )
                s.add(user)
            await s.flush()
            result = await orgs_service.create_workspace(
                s,
                actor_user=user,
                payload=OnboardingWorkspacePayload(
                    organization_name=f"Org {tag}",
                    organization_slug=f"org-{tag}-{uuid.uuid4().hex[:6]}",
                    brand_name=f"Brand {tag}",
                    brand_slug=f"brand-{tag}-{uuid.uuid4().hex[:6]}",
                    display_name=None,
                ),
            )
            await s.commit()
        orgs.append(result.organization_id)
        users.append(user.id)
        return _Workspace(user_id=user.id, org_id=result.organization_id, brand_id=result.brand_id)

    async def member(ws: _Workspace, role_slug: str) -> uuid.UUID:
        async with SessionLocal() as s:
            user = User(id=uuid.uuid4(), email=f"m-{uuid.uuid4().hex[:6]}@t.local", status="active")
            s.add(user)
            await s.flush()
            role_id = (
                await s.execute(
                    text("SELECT id FROM roles WHERE slug = :r AND is_system"), {"r": role_slug}
                )
            ).scalar_one()
            m = OrganizationMember(
                id=uuid.uuid4(),
                organization_id=ws.org_id,
                user_id=user.id,
                last_active_brand_id=ws.brand_id,
            )
            s.add(m)
            await s.flush()
            s.add(MemberRole(id=uuid.uuid4(), member_id=m.id, role_id=role_id))
            await s.commit()
        users.append(user.id)
        return user.id

    async def second_brand(ws: _Workspace) -> uuid.UUID:
        brand = uuid.uuid4()
        async with SessionLocal() as s:
            await s.execute(
                text(
                    "INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                    "VALUES (:i,:o,:s,'Second',:u)"
                ),
                {"i": brand, "o": ws.org_id, "s": f"b2-{uuid.uuid4().hex[:6]}", "u": ws.user_id},
            )
            await s.commit()
        return brand

    try:
        yield SimpleNamespace(
            workspace=workspace, member=member, second_brand=second_brand, calls=calls
        )
    finally:
        app.dependency_overrides.pop(require_user, None)
        async with SessionLocal() as s:
            for stmt in (
                "DELETE FROM ai_audit_events WHERE organization_id = ANY(:o)",
                "DELETE FROM creative_generation_job WHERE organization_id = ANY(:o)",
                "DELETE FROM member_roles WHERE member_id IN "
                "(SELECT id FROM organization_members WHERE organization_id = ANY(:o))",
                "DELETE FROM organization_members WHERE organization_id = ANY(:o)",
                "DELETE FROM audit_events WHERE organization_id = ANY(:o)",
                "DELETE FROM brands WHERE organization_id = ANY(:o)",
                "DELETE FROM organizations WHERE id = ANY(:o)",
            ):
                await s.execute(text(stmt), {"o": orgs})
            await s.execute(text("DELETE FROM users WHERE id = ANY(:u)"), {"u": users})
            await s.commit()


async def _count_jobs(org_id: uuid.UUID) -> int:
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        return int(
            (
                await s.execute(
                    text("SELECT count(*) FROM creative_generation_job WHERE organization_id = :o"),
                    {"o": org_id},
                )
            ).scalar_one()
        )


@pytest.mark.asyncio
async def test_http_keyless_request_is_unchanged(http_env):
    from aicmo.modules.creative.gateway.schemas import JobResponse

    ws = await http_env.workspace("keyless")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws), json=_BODY)
    assert r.status_code == 201, r.text
    # Every pre-existing field is still there; CS-4.1b.3 adds only `replayed`, which
    # is truthfully False (this request created the job).
    assert set(r.json()) == set(JobResponse.model_fields) | {"replayed"}
    assert r.json()["replayed"] is False
    assert r.json()["status"] == "succeeded"
    assert "location" not in r.headers and "retry-after" not in r.headers


@pytest.mark.asyncio
async def test_http_created_then_replayed(http_env):
    ws = await http_env.workspace("replay")
    _as_user(ws.user_id)
    key = _key()
    async with _client() as c:
        first = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        again = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        compat = await c.post(_URL, headers=_hdr(ws, extra={"X-Idempotency-Key": key}), json=_BODY)
        both = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": key, "X-Idempotency-Key": key}),
            json=_BODY,
        )
    assert first.status_code == 201, first.text
    assert [again.status_code, compat.status_code, both.status_code] == [200, 200, 200]
    assert again.json()["id"] == compat.json()["id"] == both.json()["id"] == first.json()["id"]
    assert again.json()["results"][0]["image_url"]  # the existing result, signed
    assert http_env.calls["n"] == 1 and await _count_jobs(ws.org_id) == 1


@pytest.mark.asyncio
async def test_http_compat_header_alone_creates(http_env):
    ws = await http_env.workspace("compat")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"X-Idempotency-Key": _key()}), json=_BODY)
    assert r.status_code == 201, r.text


@pytest.mark.asyncio
async def test_http_running_job_is_returned_with_202(http_env):
    ws = await http_env.workspace("running")
    _as_user(ws.user_id)
    key = _key()
    tenant = cast(
        TenantContext,
        SimpleNamespace(organization_id=ws.org_id, brand_id=ws.brand_id, user_id=str(ws.user_id)),
    )
    job_id = await _seed_keyed_job(tenant, key, status="running")
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
    assert r.status_code == 202, r.text
    assert r.json()["id"] == str(job_id) and r.json()["status"] == "running"
    assert http_env.calls["n"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,code",
    [
        ({"Idempotency-Key": "a" * 20, "X-Idempotency-Key": "b" * 20}, "idempotency_key_mismatch"),
        ({"Idempotency-Key": "too-short"}, "idempotency_key_invalid"),
        ({"Idempotency-Key": "a" * 101}, "idempotency_key_invalid"),
        ({"X-Idempotency-Key": "bad key with spaces"}, "idempotency_key_invalid"),
    ],
)
async def test_http_unusable_keys_get_400_and_create_nothing(http_env, headers, code):
    ws = await http_env.workspace("bad")
    _as_user(ws.user_id)
    async with _client() as c:
        r = await c.post(_URL, headers=_hdr(ws, extra=headers), json=_BODY)
    assert r.status_code == 400, r.text
    assert r.json()["code"] == code and isinstance(r.json()["detail"], str)
    assert await _count_jobs(ws.org_id) == 0 and http_env.calls["n"] == 0


@pytest.mark.asyncio
async def test_http_oversized_key_is_not_truncated_onto_an_existing_job(http_env):
    ws = await http_env.workspace("trunc")
    _as_user(ws.user_id)
    key = "k" * 100
    async with _client() as c:
        first = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        longer = await c.post(
            _URL, headers=_hdr(ws, extra={"Idempotency-Key": key + "k"}), json=_BODY
        )
    assert first.status_code == 201 and longer.status_code == 400
    assert await _count_jobs(ws.org_id) == 1


@pytest.mark.asyncio
async def test_http_same_key_different_payload_is_a_generic_409(http_env):
    ws = await http_env.workspace("diff")
    _as_user(ws.user_id)
    key = _key()
    async with _client() as c:
        first = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        other = await c.post(
            _URL,
            headers=_hdr(ws, extra={"Idempotency-Key": key}),
            json={**_BODY, "prompt": "a blue shoe"},
        )
    assert first.status_code == 201
    assert other.status_code == 409, other.text
    assert other.json() == {"detail": service._CONFLICT_MESSAGE, "code": "idempotency_key_reused"}
    assert first.json()["id"] not in other.text
    assert http_env.calls["n"] == 1


@pytest.mark.asyncio
async def test_http_other_member_of_the_brand_gets_generic_409(http_env):
    ws = await http_env.workspace("member")
    editor = await http_env.member(ws, "editor")  # has content.create
    key = _key()
    _as_user(ws.user_id)
    async with _client() as c:
        first = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        _as_user(editor)
        stolen = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
    assert first.status_code == 201
    assert stolen.status_code == 409, stolen.text
    assert set(stolen.json()) == {"detail", "code"}
    for secret in (first.json()["id"], "image_url", "succeeded", "a red shoe"):
        assert secret not in stolen.text
    assert http_env.calls["n"] == 1


@pytest.mark.asyncio
async def test_http_member_without_permission_is_refused_before_idempotency(http_env):
    ws = await http_env.workspace("viewer")
    viewer = await http_env.member(ws, "viewer")  # no content.create
    key = _key()
    _as_user(ws.user_id)
    async with _client() as c:
        first = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
        _as_user(viewer)
        denied = await c.post(_URL, headers=_hdr(ws, extra={"Idempotency-Key": key}), json=_BODY)
    assert first.status_code == 201
    assert denied.status_code == 403, denied.text
    assert first.json()["id"] not in denied.text and "image_url" not in denied.text


@pytest.mark.asyncio
async def test_http_cross_organization_and_cross_brand_never_see_the_job(http_env):
    a = await http_env.workspace("orga")
    b = await http_env.workspace("orgb")
    a_brand2 = await http_env.second_brand(a)
    key = _key()
    async with _client() as c:
        _as_user(a.user_id)
        original = await c.post(_URL, headers=_hdr(a, extra={"Idempotency-Key": key}), json=_BODY)
        other_brand = await c.post(
            _URL, headers=_hdr(a, brand_id=a_brand2, extra={"Idempotency-Key": key}), json=_BODY
        )
        _as_user(b.user_id)
        other_org = await c.post(_URL, headers=_hdr(b, extra={"Idempotency-Key": key}), json=_BODY)
        peek = await c.get(f"{_URL}/{original.json()['id']}", headers=_hdr(b))
        foreign_brand = await c.post(
            _URL, headers=_hdr(b, brand_id=a.brand_id, extra={"Idempotency-Key": key}), json=_BODY
        )
    assert original.status_code == 201
    assert other_brand.status_code == 201 and other_org.status_code == 201
    ids = {original.json()["id"], other_brand.json()["id"], other_org.json()["id"]}
    assert len(ids) == 3  # independent jobs, nothing replayed across scopes
    assert peek.status_code == 404
    assert foreign_brand.status_code in (403, 404)  # resolver refuses A's brand for B
    assert original.json()["id"] not in foreign_brand.text
    assert http_env.calls["n"] == 3
