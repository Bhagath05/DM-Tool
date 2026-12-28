"""CS-4.1a — gateway idempotency + durable billed-result recovery.

Every provider is mocked: NO paid call is possible from this file. Two layers:

* mocked-session tests (always run) — a fake session that models commit /
  rollback / refresh against a committed snapshot, so uncommitted changes are
  discarded exactly as a real rollback / re-read would discard them;
* Postgres tests (skip when PG is unreachable) — real row locks, a real
  "restart" (fresh sessions), real cost-event de-duplication, tenant scoping.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import openai
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from aicmo.config import get_settings
from aicmo.llm.idempotency import provider_idempotency_key
from aicmo.modules.creative.gateway import executor, service
from aicmo.modules.creative.gateway.executor import (
    GenerationOutcomeUnknownError,
    GenerationOutput,
    GenerationRejectedError,
    GenerationResultUnusableError,
    classify_provider_failure,
)
from aicmo.modules.creative.gateway.models import CreativeGenerationJob
from aicmo.modules.creative.gateway.registry import catalog
from aicmo.modules.creative.storage.base import StorageRef
from aicmo.providers.images.base import ImageResultUnusableError
from aicmo.tenancy.context import TenantContext

MODEL_ID = "gpt-image-2.6-sunburst"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 64
_REQ = httpx.Request("POST", "https://api.openai.com/v1/images/generations")


@pytest.fixture(autouse=True)
def _openai_configured(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    monkeypatch.setattr(executor, "_sleep", _no_sleep)
    monkeypatch.setattr(service, "_sleep", _no_sleep)
    yield
    get_settings.cache_clear()


async def _no_sleep(_seconds: float) -> None:
    return None


def _model():
    return next(m for m in catalog() if m.model_id == MODEL_ID)


def _output(*, cost_cents: int | None = None, usage_tokens: int | None = 1492, data: bytes = PNG):
    return GenerationOutput(
        image_bytes=data,
        mime="image/png",
        width=1024,
        height=1024,
        cost_cents=cost_cents,
        duration_ms=15,
        model=MODEL_ID,
        provider="openai",
        usage_tokens=usage_tokens,
        provider_request_id="req_test_123",
        provider_attempts=1,
    )


def _tenant(org=None, brand=None, user=None) -> TenantContext:
    return cast(
        TenantContext,
        SimpleNamespace(
            organization_id=org or uuid.uuid4(),
            brand_id=brand or uuid.uuid4(),
            user_id="user_1",
            user_uuid=user,
        ),
    )


class FakeSession:
    """Single-session stand-in. ``refresh``/``rollback`` restore the last COMMITTED
    snapshot (like a real re-read / rollback); ``in_txn`` tracks an open
    transaction so tests can assert none is held across the provider call."""

    _FIELDS = ("results", "params", "status", "error_message", "attempt_count")

    def __init__(self) -> None:
        self.job: CreativeGenerationJob | None = None
        self.snapshot: dict[str, Any] = {}
        self.commits = 0
        self.rollbacks = 0
        self.in_txn = False

    def add(self, obj: Any) -> None:
        if isinstance(obj, CreativeGenerationJob):
            self.job = obj
        self.in_txn = True

    async def flush(self) -> None:
        self.in_txn = True

    async def commit(self) -> None:
        if self.job is not None:
            self.snapshot = {f: copy.deepcopy(getattr(self.job, f)) for f in self._FIELDS}
        self.commits += 1
        self.in_txn = False

    def _restore(self) -> None:
        if self.job is not None and self.snapshot:
            for f, v in self.snapshot.items():
                setattr(self.job, f, copy.deepcopy(v))

    async def rollback(self) -> None:
        self._restore()
        self.rollbacks += 1
        self.in_txn = False

    async def refresh(self, obj: Any, **kwargs: Any) -> None:
        self._restore()
        if kwargs.get("with_for_update"):
            self.in_txn = True

    async def execute(self, _stmt: Any) -> Any:
        self.in_txn = True
        return SimpleNamespace(scalar_one_or_none=lambda: self.job)


class MemStorage:
    name = "local"

    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.puts: list[str] = []
        self.objects: dict[str, bytes] = {}

    def put(self, *, key: str, data: bytes, content_type: str) -> StorageRef:
        self.puts.append(key)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise OSError("disk unavailable at /secret/mount")
        self.objects[key] = data
        return StorageRef(backend="local", key=key)

    def signed_url(self, ref: StorageRef, *, expires_s: int = 3600) -> str:
        return f"/api/v1/media/creative?key={ref.key}&exp=1&sig=deadbeef"

    def delete(self, ref: StorageRef) -> None:
        self.objects.pop(ref.key, None)


class Recorder:
    def __init__(self) -> None:
        self.costs: list[dict] = []
        self.audits: list[dict] = []
        self.cost_failures = 0

    async def cost(self, session, **kwargs):
        if self.cost_failures > 0:
            self.cost_failures -= 1
            raise RuntimeError("cost ledger unavailable")
        self.costs.append(kwargs)

    async def audit(self, session, **kwargs):
        self.audits.append(kwargs)


def _wire(
    monkeypatch,
    *,
    storage: MemStorage,
    outcome=None,
    recorder: Recorder | None = None,
    session: FakeSession | None = None,
):
    """Patch the service boundary; returns the provider-call counter."""
    calls = {"n": 0, "in_txn": [], "phase_at_call": []}
    rec = recorder or Recorder()

    async def fake_generate(model, *, prompt, aspect_ratio, resolution):
        calls["n"] += 1
        if session is not None:
            calls["in_txn"].append(session.in_txn)
            row = service._row(session.job, model.model_id)  # type: ignore[arg-type]
            calls["phase_at_call"].append(row and row["phase"])
        calls["key"] = provider_idempotency_key("image")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome or _output()

    monkeypatch.setattr(service, "generate_image", fake_generate)
    monkeypatch.setattr(service, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(service, "record_cost", rec.cost)
    monkeypatch.setattr(service, "record_ai_generation", rec.audit)
    # CS-4.3.3 — the fake session runs no SQL; record reservation calls instead.
    from tests.creative import reservation_fakes

    calls["reservations"] = reservation_fakes.install(monkeypatch, service)
    return calls, rec


async def _run(session, tenant=None):
    return await service.run_generation(
        cast(AsyncSession, session),
        tenant=tenant or _tenant(),
        mode="auto",
        task="image.generate",
        prompt="a red shoe",
        model_ids=None,
        aspect_ratio="1:1",
        resolution="standard",
    )


def _forbid_provider(monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError("recovery must never call the image provider")

    monkeypatch.setattr(service, "generate_image", boom)
    monkeypatch.setattr(
        executor,
        "OpenAIImageGenProvider",
        lambda: (_ for _ in ()).throw(
            AssertionError("recovery must never construct the image provider")
        ),
    )


# =========================================================================
# 1 / 15 — normal request = exactly one provider call; success flow works.
# =========================================================================
@pytest.mark.asyncio
async def test_01_15_normal_request_one_provider_call_and_success_flow(monkeypatch):
    session, storage = FakeSession(), MemStorage()
    calls, rec = _wire(monkeypatch, storage=storage, session=session)
    job = await _run(session)
    assert calls["n"] == 1
    assert job.status == "succeeded"
    row = job.results[0]
    assert row["phase"] == "stored" and row["status"] == "succeeded"
    assert row["storage_key"] == f"gateway/{job.brand_id}/{job.id}/{MODEL_ID}.png"
    assert storage.objects[row["storage_key"]] == PNG
    assert row["usage_tokens"] == 1492 and row["provider_request_id"] == "req_test_123"
    # The transient capture is cleared once stored; the request params remain.
    assert "capture" not in job.params and job.params["aspect_ratio"] == "1:1"
    assert len(rec.audits) == 1


@pytest.mark.asyncio
async def test_01b_claim_is_durable_and_no_txn_is_held_during_provider_call(monkeypatch):
    session, storage = FakeSession(), MemStorage()
    calls, _ = _wire(monkeypatch, storage=storage, session=session)
    await _run(session)
    # When the provider ran, `provider_started` was already COMMITTED (the
    # snapshot is what a crash would leave) and no transaction/lock was open.
    assert calls["phase_at_call"] == ["provider_started"]
    assert calls["in_txn"] == [False]


# =========================================================================
# 2 — an internal retry reuses the SAME idempotency key (and only for
#     provably-unprocessed failures); SDK hidden retries are disabled.
# =========================================================================
def _never_connected() -> Exception:
    try:
        raise httpx.ConnectError("connection refused")
    except httpx.ConnectError as err:
        exc = openai.APIConnectionError(request=_REQ)
        exc.__cause__ = err
        return exc


def _rate_limited(code: str | None = None) -> Exception:
    body = {"code": code, "message": "slow down"} if code else None
    return openai.RateLimitError(
        "rate limited", response=httpx.Response(429, request=_REQ), body=body
    )


class ScriptedProvider:
    """Stands in for OpenAIImageGenProvider; records the key + retry budget."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.keys: list[str | None] = []
        self.retry_budgets: list[int | None] = []

    async def generate(self, request):
        self.keys.append(provider_idempotency_key("image"))
        self.retry_budgets.append(request.provider_max_retries)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if step == "hang":
            await asyncio.sleep(1)
        return SimpleNamespace(
            image_bytes=PNG,
            mime="image/png",
            provider="openai",
            model=MODEL_ID,
            seed=None,
            width=1024,
            height=1024,
            cost_cents=None,
            duration_ms=10,
            usage_tokens=1492,
            provider_request_id="req_x",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("first_failure", [_never_connected, _rate_limited])
async def test_02_internal_retry_reuses_same_key(monkeypatch, first_failure):
    provider = ScriptedProvider([first_failure(), "ok"])
    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: provider)
    session, storage = FakeSession(), MemStorage()
    _, _ = _wire(monkeypatch, storage=storage)
    monkeypatch.setattr(service, "generate_image", executor.generate_image)  # real executor
    job = await _run(session)
    assert job.status == "succeeded"
    assert len(provider.keys) == 2
    assert provider.keys[0] is not None and provider.keys[0] == provider.keys[1]
    assert provider.retry_budgets == [0, 0]  # SDK's own hidden retries disabled
    assert job.results[0]["provider_attempts"] == 2


def test_02b_operation_identity_is_stable_and_distinct():
    job_a, job_b = uuid.uuid4(), uuid.uuid4()
    assert service._operation_id(job_a, "m1") == service._operation_id(job_a, "m1")
    assert service._operation_id(job_a, "m1") != service._operation_id(job_a, "m2")
    assert service._operation_id(job_a, "m1") != service._operation_id(job_b, "m1")


# =========================================================================
# 3 — duplicate execution of one logical operation cannot start a second
#     provider call (claim = compare-and-set on the committed phase).
# =========================================================================
@pytest.mark.asyncio
async def test_03_second_executor_on_claimed_operation_never_calls_provider(monkeypatch):
    session, storage = FakeSession(), MemStorage()
    calls, _ = _wire(monkeypatch, storage=storage)
    job = await _run(session)
    assert calls["n"] == 1
    ref = service._JobRef(job.id, job.organization_id, job.brand_id)
    with capture_logs() as logs:
        await service._run_operation(
            cast(AsyncSession, session),
            ref,
            job,
            _model(),
            storage,
            task="image.generate",
            prompt="p",
            aspect_ratio="1:1",
            resolution="standard",
        )
    assert calls["n"] == 1
    assert any(e["event"] == "gateway.operation.claim_lost" for e in logs)


# =========================================================================
# 4 — definitive pre-provider failures.
# =========================================================================
@pytest.mark.asyncio
async def test_04_definitive_pre_provider_failures(monkeypatch):
    # (a) never connected on every attempt → bounded, then definitively not sent.
    provider = ScriptedProvider([_never_connected() for _ in range(executor._MAX_ATTEMPTS)])
    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: provider)
    with pytest.raises(GenerationRejectedError) as caught:
        await executor.generate_image(_model(), prompt="p", aspect_ratio="1:1", resolution=None)
    assert caught.value.outcome == "failed" and caught.value.code == "not_submitted"
    assert len(provider.keys) == executor._MAX_ATTEMPTS  # bounded
    # (b) no executor for the model → rejected before any provider is built.
    other = SimpleNamespace(provider="google", model_id="nano")
    with pytest.raises(GenerationRejectedError, match="No server-side executor"):
        await executor.generate_image(other, prompt="p", aspect_ratio="1:1", resolution=None)  # type: ignore[arg-type]
    # (c) unsupported task → provider_failed without a provider call.
    session, storage = FakeSession(), MemStorage()
    calls, _ = _wire(monkeypatch, storage=storage)
    job = await _run(session)
    ref = service._JobRef(job.id, job.organization_id, job.brand_id)
    job2 = CreativeGenerationJob(
        id=uuid.uuid4(),
        organization_id=ref.organization_id,
        brand_id=ref.brand_id,
        user_id="u",
        mode="auto",
        task="video.generate",
        status="running",
        prompt="p",
        params={},
        explanation="",
        results=[service._new_row(ref.id, _model())],
        attempt_count=0,
    )
    s2 = FakeSession()
    s2.add(job2)
    await s2.commit()
    before = calls["n"]
    await service._run_operation(
        cast(AsyncSession, s2),
        service._JobRef(job2.id, ref.organization_id, ref.brand_id),
        job2,
        _model(),
        storage,
        task="video.generate",
        prompt="p",
        aspect_ratio="1:1",
        resolution=None,
    )
    assert calls["n"] == before
    assert job2.results[0]["phase"] == "provider_failed"


# =========================================================================
# 5 — ambiguous outcomes never trigger a second paid request.
# =========================================================================
def _ambiguous_cases():
    def read_timeout():
        try:
            raise httpx.ReadTimeout("read timed out")
        except httpx.ReadTimeout as err:
            exc = openai.APITimeoutError(request=_REQ)
            exc.__cause__ = err
            return exc

    def reset_after_send():
        try:
            raise httpx.ReadError("connection reset by peer")
        except httpx.ReadError as err:
            exc = openai.APIConnectionError(request=_REQ)
            exc.__cause__ = err
            return exc

    return [
        read_timeout,
        reset_after_send,
        lambda: openai.InternalServerError(
            "boom", response=httpx.Response(500, request=_REQ), body=None
        ),
        lambda: openai.APIStatusError(
            "timeout", response=httpx.Response(408, request=_REQ), body=None
        ),
        lambda: openai.ConflictError(
            "conflict", response=httpx.Response(409, request=_REQ), body=None
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("make", _ambiguous_cases())
async def test_05_ambiguous_outcome_is_not_retried(monkeypatch, make):
    provider = ScriptedProvider([make(), "ok", "ok"])
    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: provider)
    with pytest.raises(GenerationOutcomeUnknownError):
        await executor.generate_image(_model(), prompt="p", aspect_ratio="1:1", resolution=None)
    assert len(provider.keys) == 1


@pytest.mark.asyncio
async def test_05b_local_deadline_is_unknown_and_recorded_as_such(monkeypatch):
    monkeypatch.setattr(executor, "_TIMEOUT_S", 0.01)
    provider = ScriptedProvider(["hang", "ok"])
    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: provider)
    session, storage = FakeSession(), MemStorage()
    _wire(monkeypatch, storage=storage)
    monkeypatch.setattr(service, "generate_image", executor.generate_image)
    job = await _run(session)
    assert len(provider.keys) == 1
    row = job.results[0]
    assert row["phase"] == "provider_unknown" and row["status"] == "unknown"
    assert row["error_code"] == "local_deadline" and "may still have" in row["error"]
    assert job.status == "outcome_unknown" and job.status in service.TERMINAL_JOB_STATUSES
    assert storage.puts == []


# =========================================================================
# 6 — provider idempotency limitations are represented, not assumed.
# =========================================================================
def test_06_classification_never_trusts_the_idempotency_key():
    # Even though every request carries an Idempotency-Key, a 5xx is UNKNOWN (no
    # documented replay guarantee for Images) — never auto-retried.
    assert (
        classify_provider_failure(
            openai.InternalServerError("x", response=httpx.Response(503, request=_REQ), body=None)
        )[0]
        == "unknown"
    )
    assert classify_provider_failure(TimeoutError())[0] == "unknown"
    assert classify_provider_failure(_never_connected()) == ("retry", "not_submitted")
    assert classify_provider_failure(_rate_limited())[0] == "retry"
    assert classify_provider_failure(_rate_limited("insufficient_quota"))[0] == "failed"
    # An implicit __context__ is never used to prove "not sent".
    try:
        try:
            raise httpx.ConnectError("old")
        except httpx.ConnectError:
            raise RuntimeError("unrelated") from None
    except RuntimeError as exc:
        exc.__cause__ = None
        exc.__suppress_context__ = False
        assert classify_provider_failure(exc)[0] != "retry"


@pytest.mark.asyncio
async def test_06b_adapter_sends_key_only_in_scope_and_disables_sdk_retries(monkeypatch):
    from aicmo.llm.idempotency import generation_idempotency_scope
    from aicmo.providers.images.base import ImageRenderRequest
    from aicmo.providers.images.openai import OpenAIImageProvider

    seen: dict[str, Any] = {}

    class _Images:
        async def generate(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                data=[SimpleNamespace(b64_json=base64.b64encode(PNG).decode())],
                usage=SimpleNamespace(total_tokens=7),
                _request_id="req_abc",
            )

    class _Client:
        images = _Images()

        def with_options(self, **opts):
            seen["with_options"] = opts
            return self

    provider = OpenAIImageProvider()
    provider._client = _Client()  # type: ignore[assignment]
    with generation_idempotency_scope("op-1"):
        out = await provider.render(ImageRenderRequest(prompt="p", provider_max_retries=0))
    assert seen["extra_headers"]["Idempotency-Key"].startswith("dmtool-gen-")
    assert seen["with_options"] == {"max_retries": 0}
    assert out.provider_request_id == "req_abc" and out.usage_tokens == 7
    seen.clear()
    await provider.render(ImageRenderRequest(prompt="p"))  # visuals path: unchanged
    assert seen["extra_headers"] is None and "with_options" not in seen


@pytest.mark.asyncio
async def test_06c_adapter_reports_unusable_response_with_usage(monkeypatch):
    from aicmo.providers.images.base import ImageRenderRequest
    from aicmo.providers.images.openai import OpenAIImageProvider

    class _Images:
        async def generate(self, **kwargs):
            return SimpleNamespace(data=[], usage=SimpleNamespace(total_tokens=55))

    provider = OpenAIImageProvider()
    provider._client = SimpleNamespace(images=_Images())  # type: ignore[assignment]
    with pytest.raises(ImageResultUnusableError) as caught:
        await provider.render(ImageRenderRequest(prompt="p"))
    assert caught.value.usage_tokens == 55
    assert isinstance(caught.value, RuntimeError)  # back-compatible with old callers


# =========================================================================
# 7 / 8 — storage failure after provider success: recoverable, and recovery
#         re-uses the captured bytes without calling the provider.
# =========================================================================
@pytest.mark.asyncio
async def test_07_storage_failure_preserves_recoverable_state(monkeypatch):
    session, storage = FakeSession(), MemStorage(fail_times=99)
    calls, _ = _wire(monkeypatch, storage=storage)
    job = await _run(session)
    assert calls["n"] == 1
    row = job.results[0]
    assert row["phase"] == "storage_pending" and row["status"] == "pending"
    assert row["result_captured"] is True and row["storage_attempts"] == 2
    assert row["usage_tokens"] == 1492
    assert row["last_storage_error"] == "OSError"  # class only, never the message
    assert "/secret/mount" not in str(job.results)
    cap = job.params["capture"][MODEL_ID]
    assert base64.b64decode(cap["b64"]) == PNG
    assert cap["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert job.status == "recovering"


@pytest.mark.asyncio
async def test_08_recovery_retries_storage_without_calling_provider(monkeypatch):
    session, storage = FakeSession(), MemStorage(fail_times=2)
    calls, _ = _wire(monkeypatch, storage=storage)
    tenant = _tenant()
    job = await _run(session, tenant)
    assert job.status == "recovering" and calls["n"] == 1
    _forbid_provider(monkeypatch)
    with capture_logs() as logs:
        recovered = await service.recover_job(
            cast(AsyncSession, session), tenant=tenant, job_id=job.id
        )
    assert recovered is not None
    row = recovered.results[0]
    assert row["phase"] == "stored" and storage.objects[row["storage_key"]] == PNG
    assert "capture" not in recovered.params
    assert recovered.status == "succeeded"
    assert {"gateway.storage.stored", "gateway.storage.recovered"} <= {e["event"] for e in logs}


# =========================================================================
# 9 / 10 — accounting failure preserves the result; accounting recovery never
#          invokes the provider.
# =========================================================================
@pytest.mark.asyncio
async def test_09_10_accounting_failure_then_recovery(monkeypatch):
    rec = Recorder()
    rec.cost_failures = 1
    session, storage = FakeSession(), MemStorage()
    calls, _ = _wire(monkeypatch, storage=storage, outcome=_output(cost_cents=4), recorder=rec)
    tenant = _tenant()
    job = await _run(session, tenant)
    row = job.results[0]
    assert row["phase"] == "stored" and row["status"] == "succeeded"  # image kept + usable
    assert row["accounting"] == "pending" and row["last_accounting_error"] == "RuntimeError"
    assert job.status == "recovering" and rec.costs == []
    _forbid_provider(monkeypatch)
    with capture_logs() as logs:
        recovered = await service.recover_job(
            cast(AsyncSession, session), tenant=tenant, job_id=job.id
        )
    assert recovered is not None and recovered.results[0]["accounting"] == "recorded"
    assert len(rec.costs) == 1 and rec.costs[0]["cost_cents"] == 4
    assert recovered.status == "succeeded" and calls["n"] == 1
    assert "gateway.accounting.recovered" in {e["event"] for e in logs}


# =========================================================================
# 12 — repeated recovery never duplicates assets or accounting events.
# =========================================================================
@pytest.mark.asyncio
async def test_12_repeated_recovery_is_idempotent(monkeypatch):
    rec = Recorder()
    rec.cost_failures = 1
    session, storage = FakeSession(), MemStorage(fail_times=2)
    _wire(monkeypatch, storage=storage, outcome=_output(cost_cents=4), recorder=rec)
    tenant = _tenant()
    job = await _run(session, tenant)
    _forbid_provider(monkeypatch)
    for _ in range(3):
        await service.recover_job(cast(AsyncSession, session), tenant=tenant, job_id=job.id)
    assert len(rec.costs) == 1
    successful_puts = [k for k in storage.puts if k in storage.objects]
    assert len(storage.objects) == 1 and len(storage.puts) == 3  # 2 failed + 1 stored
    assert len(set(successful_puts)) == 1
    assert len(rec.audits) == 1  # audit is written once, by the request path


# =========================================================================
# 14 — terminal jobs cannot be reopened; illegal transitions are refused.
# =========================================================================
@pytest.mark.asyncio
async def test_14_terminal_jobs_are_never_reopened(monkeypatch):
    session, storage = FakeSession(), MemStorage()
    _wire(monkeypatch, storage=storage)
    tenant = _tenant()
    job = await _run(session, tenant)
    assert job.status == "succeeded"
    commits = session.commits
    _forbid_provider(monkeypatch)
    again = await service.recover_job(cast(AsyncSession, session), tenant=tenant, job_id=job.id)
    assert again is not None and again.status == "succeeded"
    assert storage.puts == [again.results[0]["storage_key"]]
    # A tampered row cannot drag a terminal job back to a non-terminal status.
    job.results = [{**job.results[0], "phase": "storage_pending"}]
    await session.commit()
    ref = service._JobRef(job.id, job.organization_id, job.brand_id)
    await service._finalize(cast(AsyncSession, session), ref, job)
    assert job.status == "succeeded" and session.commits > commits
    for src, dst in [
        ("stored", "storage_pending"),
        ("provider_unknown", "provider_started"),
        ("provider_failed", "provider_started"),
        ("storage_pending", "provider_started"),
    ]:
        probe = SimpleNamespace(results=[{"model_id": "m", "phase": src}])
        with pytest.raises(service.InvalidTransitionError):
            service._set_row(probe, "m", phase=dst)  # type: ignore[arg-type]


# =========================================================================
# 16 — provider error behaviour.
# =========================================================================
@pytest.mark.asyncio
async def test_16_provider_errors(monkeypatch):
    # Definitive rejection: failed, safe message, no storage, no retry.
    session, storage = FakeSession(), MemStorage()
    calls, rec = _wire(
        monkeypatch,
        storage=storage,
        outcome=GenerationRejectedError(
            "Your prompt was refused", code="BadRequestError", provider_attempts=1
        ),
    )
    job = await _run(session)
    assert calls["n"] == 1 and job.status == "failed"
    assert (
        job.results[0]["phase"] == "provider_failed"
        and job.error_message == "Your prompt was refused"
    )
    assert storage.puts == [] and rec.costs == []
    # Unusable (billed) response: failed, usage preserved, never retried.
    session, storage = FakeSession(), MemStorage()
    calls, _ = _wire(
        monkeypatch,
        storage=storage,
        outcome=GenerationResultUnusableError(
            "no image", code="result_unusable", provider_attempts=1, usage_tokens=321
        ),
    )
    job = await _run(session)
    assert calls["n"] == 1 and job.results[0]["phase"] == "result_unusable"
    assert job.results[0]["usage_tokens"] == 321
    # Secrets in a raw provider message never reach the row.
    bad = openai.BadRequestError(
        "invalid key sk-live-SECRET", response=httpx.Response(400, request=_REQ), body=None
    )
    provider = ScriptedProvider([bad])
    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: provider)
    with pytest.raises(GenerationRejectedError) as caught:
        await executor.generate_image(_model(), prompt="p", aspect_ratio="1:1", resolution=None)
    assert "sk-live" not in str(caught.value) and len(provider.keys) == 1
    # An unexpected executor crash is treated as an UNKNOWN outcome (not failed).
    session, storage = FakeSession(), MemStorage()
    _wire(monkeypatch, storage=storage, outcome=KeyError("bug"))
    job = await _run(session)
    assert job.results[0]["phase"] == "provider_unknown" and job.status == "outcome_unknown"


# =========================================================================
# 17 — signed URLs only for stored results.
# =========================================================================
@pytest.mark.asyncio
async def test_17_signed_url_only_once_stored(monkeypatch):
    from aicmo.modules.creative.gateway import router as gw_router

    session, storage = FakeSession(), MemStorage(fail_times=2)
    _wire(monkeypatch, storage=storage)
    monkeypatch.setattr(gw_router, "get_storage_backend", lambda: storage)
    tenant = _tenant()
    job = await _run(session, tenant)
    out = gw_router._job_out(job)
    assert out.results[0].status == "pending" and out.results[0].image_url is None
    assert out.results[0].phase == "storage_pending"
    body = out.model_dump_json()
    # The captured payload never leaves the server (check the payload + keys, not a
    # bare "b64" substring, which a random job UUID can legitimately contain).
    assert base64.b64encode(PNG).decode() not in body
    assert '"b64"' not in body and '"capture"' not in body and '"sha256"' not in body
    await service.recover_job(cast(AsyncSession, session), tenant=tenant, job_id=job.id)
    out = gw_router._job_out(job)
    assert out.results[0].status == "succeeded" and "sig=" in (out.results[0].image_url or "")


# =========================================================================
# 18 — cost / usage semantics stay honest.
# =========================================================================
@pytest.mark.asyncio
async def test_18_cost_and_usage_are_honest(monkeypatch):
    session, storage = FakeSession(), MemStorage()
    _, rec = _wire(
        monkeypatch, storage=storage, outcome=_output(cost_cents=None, usage_tokens=1492)
    )
    job = await _run(session)
    row = job.results[0]
    assert row["cost_cents"] is None and row["accounting"] == "not_applicable"
    assert row["usage_tokens"] == 1492 and rec.costs == []  # never a fabricated cost event
    session, storage = FakeSession(), MemStorage()
    _, rec = _wire(monkeypatch, storage=storage, outcome=_output(cost_cents=4))
    job = await _run(session)
    assert job.results[0]["accounting"] == "recorded" and len(rec.costs) == 1


# =========================================================================
# Observability — distinct lifecycle events; never bytes / keys / prompts.
# =========================================================================
@pytest.mark.asyncio
async def test_observability_events_and_redaction(monkeypatch):
    rec = Recorder()
    rec.cost_failures = 1
    provider = ScriptedProvider(["ok"])
    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: provider)
    session, storage = FakeSession(), MemStorage(fail_times=2)
    _wire(monkeypatch, storage=storage, recorder=rec)
    monkeypatch.setattr(service, "generate_image", executor.generate_image)

    async def priced(*a, **k):
        out = await executor.generate_image(*a, **k)
        return GenerationOutput(**{**out.__dict__, "cost_cents": 4})

    monkeypatch.setattr(service, "generate_image", priced)
    tenant = _tenant()
    with capture_logs() as logs:
        job = await _run(session, tenant)
        await service.recover_job(cast(AsyncSession, session), tenant=tenant, job_id=job.id)
    events = {e["event"] for e in logs}
    assert {
        "gateway.provider_call.initiated",
        "gateway.provider_call.succeeded",
        "gateway.provider_result.captured",
        "gateway.storage.pending",
        "gateway.accounting.pending",
        "gateway.storage.recovered",
        "gateway.accounting.recovered",
    } <= events
    blob = repr(logs)
    b64 = base64.b64encode(PNG).decode()
    assert b64 not in blob and "a red shoe" not in blob and "sk-test" not in blob
    assert "dmtool-gen-" not in blob and "/secret/mount" not in blob


@pytest.mark.asyncio
async def test_recovery_exhaustion_is_bounded_and_preserves_payload(monkeypatch):
    session, storage = FakeSession(), MemStorage(fail_times=10_000)
    _wire(monkeypatch, storage=storage)
    tenant = _tenant()
    job = await _run(session, tenant)
    ref = service._JobRef(job.id, job.organization_id, job.brand_id)
    _forbid_provider(monkeypatch)
    far = service._now() + timedelta(days=1)
    with capture_logs() as logs:
        for i in range(20):  # automatic sweeps stop once exhausted
            await service._recover(
                cast(AsyncSession, session),
                ref,
                job,
                now=far + timedelta(hours=2 * i),
                manual=False,
                storage=storage,
            )
    row = job.results[0]
    assert row["storage_attempts"] == service._RECOVERY_MAX_ATTEMPTS
    assert row["storage_exhausted"] is True and row["phase"] == "storage_pending"
    assert job.params["capture"][MODEL_ID]["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert any(e["event"] == "gateway.recovery.exhausted" for e in logs)


# =========================================================================
# Postgres-backed: real row locks, restart, tenant scope, real cost events.
# =========================================================================
def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


@pytest_asyncio.fixture()
async def pg_tenant():
    from sqlalchemy import text

    from aicmo.db.session import SessionLocal

    made: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def make() -> TenantContext:
        tag = uuid.uuid4().hex[:8]
        org, brand, user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with SessionLocal() as s:
            await s.execute(
                text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
                {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"},
            )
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
        return _tenant(org, brand, user)

    yield make
    async with SessionLocal() as s:
        for org, user in made:
            await s.execute(
                text("DELETE FROM creative_cost_event WHERE organization_id = :o"), {"o": org}
            )
            await s.execute(
                text("DELETE FROM ai_audit_events WHERE organization_id = :o"), {"o": org}
            )
            await s.execute(
                text("DELETE FROM creative_generation_job WHERE organization_id = :o"), {"o": org}
            )
            await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
            await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.commit()


async def _pg_job(job_id: uuid.UUID):
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        return await s.get(CreativeGenerationJob, job_id)


async def _cost_events(org: uuid.UUID) -> int:
    from sqlalchemy import text

    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        return int(
            (
                await s.execute(
                    text("SELECT count(*) FROM creative_cost_event WHERE organization_id = :o"),
                    {"o": org},
                )
            ).scalar_one()
        )


def _wire_pg(monkeypatch, *, storage: MemStorage, outcome=None):
    calls = {"n": 0}

    async def fake_generate(model, *, prompt, aspect_ratio, resolution):
        calls["n"] += 1
        await asyncio.sleep(0.05)
        return outcome or _output()

    monkeypatch.setattr(service, "generate_image", fake_generate)
    monkeypatch.setattr(service, "get_storage_backend", lambda: storage)
    return calls


@requires_pg
@pytest.mark.asyncio
async def test_pg_03_concurrent_executors_start_one_provider_call(monkeypatch, pg_tenant):
    from aicmo.db.session import SessionLocal

    tenant = await pg_tenant()
    storage = MemStorage()
    calls = _wire_pg(monkeypatch, storage=storage)
    job_id = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(
            CreativeGenerationJob(
                id=job_id,
                organization_id=tenant.organization_id,
                brand_id=tenant.brand_id,
                user_id="u",
                mode="auto",
                task="image.generate",
                status="running",
                prompt="p",
                params={},
                explanation="",
                results=[service._new_row(job_id, _model())],
                attempt_count=0,
            )
        )
        await s.commit()
    ref = service._JobRef(job_id, tenant.organization_id, cast(uuid.UUID, tenant.brand_id))

    # Race widener: a claimant that has read `prepared` waits (bounded) for the
    # others to read it too before committing its claim. With the row lock the
    # others are blocked inside Postgres, so the wait just times out; without it
    # every worker would claim — this is what makes the test fail on a mutant.
    workers = 4
    arrived = {"n": 0}
    everyone = asyncio.Event()
    original_lock = service._lock

    async def widened_lock(session, ref_, job_):
        await original_lock(session, ref_, job_)
        row = service._row(job_, MODEL_ID)
        if row is not None and row["phase"] == "prepared":
            arrived["n"] += 1
            if arrived["n"] >= workers:
                everyone.set()
            try:
                await asyncio.wait_for(everyone.wait(), timeout=0.3)
            except TimeoutError:
                pass

    monkeypatch.setattr(service, "_lock", widened_lock)

    async def executor_worker():
        async with SessionLocal() as s:
            job = await s.get(CreativeGenerationJob, job_id)
            await s.commit()
            await service._run_operation(
                s,
                ref,
                cast(CreativeGenerationJob, job),
                _model(),
                storage,
                task="image.generate",
                prompt="p",
                aspect_ratio="1:1",
                resolution="standard",
            )

    await asyncio.gather(*(executor_worker() for _ in range(workers)))
    assert calls["n"] == 1
    job = await _pg_job(job_id)
    assert job is not None and job.results[0]["phase"] == "stored" and job.attempt_count == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_07_11_12_restart_recovery_without_provider(monkeypatch, pg_tenant):
    from aicmo.db.session import SessionLocal

    tenant = await pg_tenant()
    broken = MemStorage(fail_times=10_000)
    calls = _wire_pg(monkeypatch, storage=broken, outcome=_output(cost_cents=4))
    async with SessionLocal() as s:
        job = await _run(s, tenant)
    job_id = job.id
    assert calls["n"] == 1
    # "Restart": nothing in memory survives — only the database.
    persisted = await _pg_job(job_id)
    assert persisted is not None and persisted.status == "recovering"
    assert persisted.results[0]["phase"] == "storage_pending"
    assert base64.b64decode(persisted.params["capture"][MODEL_ID]["b64"]) == PNG
    assert await _cost_events(tenant.organization_id) == 1  # accounting is independent of storage
    healthy = MemStorage()
    monkeypatch.setattr(service, "get_storage_backend", lambda: healthy)
    _forbid_provider(monkeypatch)
    later = service._now() + timedelta(hours=1)
    for _ in range(3):  # repeated sweeps (12): no duplicate asset / cost event
        async with SessionLocal() as s:
            await service.sweep_recoverable_jobs(s, now=later)
    recovered = await _pg_job(job_id)
    assert recovered is not None and recovered.status == "succeeded"
    assert recovered.results[0]["phase"] == "stored" and "capture" not in recovered.params
    assert len(healthy.puts) == 1 and healthy.objects[recovered.results[0]["storage_key"]] == PNG
    assert await _cost_events(tenant.organization_id) == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_09_10_failed_cost_insert_rolls_back_atomically_then_recovers(
    monkeypatch, pg_tenant
):
    from aicmo.db.session import SessionLocal
    from aicmo.modules.creative.cost import record_cost as real_record_cost

    tenant = await pg_tenant()
    storage = MemStorage()
    _wire_pg(monkeypatch, storage=storage, outcome=_output(cost_cents=4))
    broken_once = {"left": 1}

    async def flaky_cost(session, **kwargs):
        if broken_once["left"]:
            broken_once["left"] -= 1
            # FK violation at flush: the real record_cost SWALLOWS it, so the
            # failure only surfaces at commit — which must roll back the state flip.
            kwargs = {**kwargs, "organization_id": uuid.uuid4()}
        await real_record_cost(session, **kwargs)

    monkeypatch.setattr(service, "record_cost", flaky_cost)
    async with SessionLocal() as s:
        job = await _run(s, tenant)
    persisted = await _pg_job(job.id)
    assert persisted is not None and persisted.results[0]["accounting"] == "pending"
    assert persisted.results[0]["phase"] == "stored" and persisted.status == "recovering"
    assert await _cost_events(tenant.organization_id) == 0
    _forbid_provider(monkeypatch)
    for _ in range(2):
        async with SessionLocal() as s:
            await service.recover_job(s, tenant=tenant, job_id=job.id)
    final = await _pg_job(job.id)
    assert final is not None and final.results[0]["accounting"] == "recorded"
    assert final.status == "succeeded" and await _cost_events(tenant.organization_id) == 1


@requires_pg
@pytest.mark.asyncio
async def test_pg_11_crashed_inflight_operation_becomes_unknown_never_recalled(
    monkeypatch, pg_tenant
):
    from aicmo.db.session import SessionLocal

    tenant = await pg_tenant()
    _forbid_provider(monkeypatch)
    old = service._iso(service._now() - timedelta(seconds=service._PROVIDER_STALE_S + 60))
    job_id = uuid.uuid4()
    started = {**service._new_row(job_id, _model()), "phase": "provider_started", "phase_at": old}
    prepared = {**service._new_row(job_id, _model()), "model_id": "other-model", "phase_at": old}
    async with SessionLocal() as s:
        s.add(
            CreativeGenerationJob(
                id=job_id,
                organization_id=tenant.organization_id,
                brand_id=tenant.brand_id,
                user_id="u",
                mode="compare",
                task="image.generate",
                status="running",
                prompt="p",
                params={},
                explanation="",
                results=[started, prepared],
                attempt_count=1,
            )
        )
        await s.commit()
    async with SessionLocal() as s:
        await service.sweep_recoverable_jobs(s)
    job = await _pg_job(job_id)
    assert job is not None
    phases = {r["model_id"]: r["phase"] for r in job.results}
    assert phases == {MODEL_ID: "provider_unknown", "other-model": "provider_failed"}
    assert job.status == "outcome_unknown"


@requires_pg
@pytest.mark.asyncio
async def test_pg_13_14_recovery_is_tenant_scoped_and_terminal_is_final(monkeypatch, pg_tenant):
    from aicmo.db.session import SessionLocal

    owner, stranger = await pg_tenant(), await pg_tenant()
    broken = MemStorage(fail_times=10_000)
    _wire_pg(monkeypatch, storage=broken)
    async with SessionLocal() as s:
        job = await _run(s, owner)
    healthy = MemStorage()
    monkeypatch.setattr(service, "get_storage_backend", lambda: healthy)
    _forbid_provider(monkeypatch)
    async with SessionLocal() as s:
        assert await service.recover_job(s, tenant=stranger, job_id=job.id) is None
    cross_brand = _tenant(owner.organization_id, uuid.uuid4(), owner.user_uuid)
    async with SessionLocal() as s:
        assert await service.recover_job(s, tenant=cross_brand, job_id=job.id) is None
    untouched = await _pg_job(job.id)
    assert untouched is not None and untouched.status == "recovering" and healthy.puts == []
    async with SessionLocal() as s:
        done = await service.recover_job(s, tenant=owner, job_id=job.id)
    assert done is not None and done.status == "succeeded"
    async with SessionLocal() as s:
        again = await service.recover_job(s, tenant=owner, job_id=job.id)
    assert again is not None and again.status == "succeeded" and len(healthy.puts) == 1
    async with SessionLocal() as s:
        report = await service.sweep_recoverable_jobs(s, now=service._now() + timedelta(days=1))
    assert report["storage_recovered"] == 0
    from sqlalchemy import inspect as sa_inspect

    async with SessionLocal() as s:
        listed = await service.list_jobs(s, tenant=owner)
        assert [j.id for j in listed] == [job.id]
        # Read paths never load the (transient) capture payload column.
        assert "params" in sa_inspect(listed[0]).unloaded
