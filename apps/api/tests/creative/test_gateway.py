"""CS-1 gateway selection, availability, and job execution."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.config import get_settings
from aicmo.modules.creative.gateway.executor import GenerationError, GenerationOutput, _safe_error
from aicmo.modules.creative.gateway.models import CreativeGenerationJob
from aicmo.modules.creative.gateway.registry import ModelCapability, available_for, catalog
from aicmo.modules.creative.gateway.selection import SelectionError, plan_selection
from aicmo.modules.creative.storage.base import StorageRef
from aicmo.tenancy.context import TenantContext


@pytest.fixture(autouse=True)
def _clear_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_openai_hidden_without_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    get_settings.cache_clear()
    openai = next(model for model in catalog() if model.model_id == "gpt-image-2.6-sunburst")
    assert openai.available() is False
    assert available_for("image.generate") == []


def test_openai_available_with_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    models = available_for("image.generate")
    assert [model.model_id for model in models] == ["gpt-image-2.6-sunburst"]
    # Token-priced model with no configured flat rate → no fabricated estimate.
    assert models[0].cost_cents is None
    assert models[0].cost_unit is None


def test_slideshow_and_veo_are_not_selectable(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    ids = {model.model_id for model in catalog() if model.available()}
    assert "slideshow" not in ids
    assert "veo-3.0-generate-001" not in ids
    slideshow = next(model for model in catalog() if model.model_id == "slideshow")
    assert slideshow.output_kind == "slideshow"
    assert slideshow.verified is False


def test_auto_explains_single_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    plan = plan_selection(
        mode="auto", task="image.generate", model_ids=None, aspect_ratio="1:1", resolution="standard"
    )
    assert [model.model_id for model in plan.models] == ["gpt-image-2.6-sunburst"]
    assert "only verified model" in plan.explanation


def test_manual_rejects_unavailable_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    with pytest.raises(SelectionError, match="not available"):
        plan_selection(
            mode="manual",
            task="image.generate",
            model_ids=["slideshow"],
            aspect_ratio="1:1",
            resolution="standard",
        )


def test_compare_does_not_duplicate_the_only_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    plan = plan_selection(
        mode="compare",
        task="image.generate",
        model_ids=["gpt-image-2.6-sunburst", "gpt-image-2.6-sunburst"],
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert len(plan.models) == 1
    assert "limited" in plan.explanation
    assert "not generated" in plan.explanation


def test_unsupported_aspect_is_rejected(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    with pytest.raises(SelectionError):
        plan_selection(
            mode="auto",
            task="image.generate",
            model_ids=None,
            aspect_ratio="3:2",
            resolution="standard",
        )


def test_job_lookup_filters_by_tenant():
    brand = uuid.uuid4()
    org = uuid.uuid4()
    stmt = select(CreativeGenerationJob).where(
        CreativeGenerationJob.id == uuid.uuid4(),
        CreativeGenerationJob.brand_id == brand,
        CreativeGenerationJob.organization_id == org,
    )
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    compact = str(brand).replace("-", "")
    compact_org = str(org).replace("-", "")
    assert compact in sql.replace("-", "")
    assert compact_org in sql.replace("-", "")
    message = _safe_error(RuntimeError("bad key sk-live-secret Bearer abc"))
    assert "sk-live" not in message
    assert "Bearer" not in message


@pytest.mark.asyncio
async def test_job_is_tenant_scoped_and_records_cost(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()

    from aicmo.modules.creative.gateway import service
    from tests.creative import reservation_fakes

    reservation_fakes.install(monkeypatch, service)  # fake session: no SQL

    async def fake_generate(model, *, prompt, aspect_ratio, resolution):
        assert model.model_id == "gpt-image-2.6-sunburst"
        return GenerationOutput(
            image_bytes=b"png",
            mime="image/png",
            width=1024,
            height=1024,
            cost_cents=4,
            duration_ms=12,
            model="gpt-image-2.6-sunburst",
            provider="openai",
        )

    costs = []

    async def fake_cost(session, **kwargs):
        costs.append(kwargs)

    async def fake_audit(session, **kwargs):
        return None

    class Storage:
        name = "local"

        def put(self, *, key, data, content_type):
            assert data == b"png"
            return StorageRef(backend="local", key=key)

    monkeypatch.setattr(service, "generate_image", fake_generate)
    monkeypatch.setattr(service, "record_cost", fake_cost)
    monkeypatch.setattr(service, "record_ai_generation", fake_audit)
    monkeypatch.setattr(service, "get_storage_backend", lambda: Storage())

    class Session:
        def __init__(self):
            self.added = []

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            return None

        async def commit(self):
            return None

        async def refresh(self, obj, **_kwargs):  # CS-4.1a: phases lock via with_for_update
            return None

    org = uuid.uuid4()
    brand = uuid.uuid4()
    tenant = SimpleNamespace(organization_id=org, brand_id=brand, user_id="user_1", user_uuid=None)
    job = await service.run_generation(
        cast(AsyncSession, Session()),
        tenant=cast(TenantContext, tenant),
        mode="compare",
        task="image.generate",
        prompt="a red shoe",
        model_ids=["gpt-image-2.6-sunburst", "gpt-image-2.6-sunburst"],
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert job.organization_id == org
    assert job.brand_id == brand
    assert job.status == "succeeded"
    assert len(job.results) == 1
    assert job.results[0]["cost_cents"] == 4
    assert costs[0]["brand_id"] == brand
    assert "sk-" not in str(job.results)


def test_routes_require_content_permissions():
    from aicmo.modules.creative.gateway.router import router

    def permission_of(path: str, method: str) -> str | None:
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            if route.path != path or method not in route.methods:
                continue
            for dep in route.dependant.dependencies:
                for cell in getattr(dep.call, "__closure__", None) or []:
                    value = cell.cell_contents
                    if value in {"content.create", "content.read"}:
                        return value
        return None

    assert permission_of("/creative/gateway/generations", "POST") == "content.create"
    assert permission_of("/creative/gateway/models", "GET") == "content.read"
    assert permission_of("/creative/gateway/generations/{job_id}", "GET") == "content.read"


@pytest.mark.asyncio
async def test_timeout_is_not_retried_and_reported_unknown(monkeypatch):
    # CS-4.1a: a timed-out request may still have generated (and billed) an
    # image, so it is reported as an UNKNOWN outcome and never re-sent. (Pre-CS-4.1a
    # this test pinned a second attempt — the exact unsafe behaviour removed here.)
    import asyncio

    from aicmo.modules.creative.gateway import executor
    from aicmo.modules.creative.gateway.executor import (
        GenerationOutcomeUnknownError,
        generate_image,
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    monkeypatch.setattr(executor, "_TIMEOUT_S", 0.01)
    calls = {"n": 0}

    class Slow:
        async def generate(self, request):
            calls["n"] += 1
            await asyncio.sleep(0.2)
            raise AssertionError("should have timed out")

    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: Slow())
    model = next(item for item in catalog() if item.model_id == "gpt-image-2.6-sunburst")
    with pytest.raises(GenerationOutcomeUnknownError, match="timed out"):
        await generate_image(model, prompt="shoe", aspect_ratio="1:1", resolution="standard")
    assert calls["n"] == 1


def _controlled_model(model_id: str, display_name: str) -> ModelCapability:
    """A verified image model used only by tests. It is not in the production catalog."""
    return ModelCapability(
        model_id=model_id,
        provider="openai",
        task="image.generate",
        display_name=display_name,
        output_kind="generative_image",
        aspect_ratios=("1:1",),
        resolutions=("standard",),
        max_duration_s=None,
        supports_reference_image=False,
        cost_cents=4,
        cost_unit="image",
        verified=True,
        unavailable_reason=None,
    )


def _controlled_models() -> list[ModelCapability]:
    return [
        _controlled_model("gpt-image-2.6-sunburst", "OpenAI Images"),
        _controlled_model("test-image", "Test Image"),
    ]


def test_compare_runs_two_controlled_models_once_each(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    from aicmo.modules.creative.gateway import registry, selection

    monkeypatch.setattr(registry, "catalog", _controlled_models)
    # Multi-model compare semantics, as they will behave once the CS-4.3.1 per-request
    # model limit (default 1) is raised alongside per-model spend reservation.
    monkeypatch.setattr(selection, "MAX_MODELS_PER_REQUEST", 2)
    plan = plan_selection(
        mode="compare",
        task="image.generate",
        model_ids=["gpt-image-2.6-sunburst", "test-image", "gpt-image-2.6-sunburst"],
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert [model.model_id for model in plan.models] == ["gpt-image-2.6-sunburst", "test-image"]
    assert "Compare will run 2 models" in plan.explanation
    auto = plan_selection(
        mode="auto",
        task="image.generate",
        model_ids=None,
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert auto.models[0].model_id == "gpt-image-2.6-sunburst"
    assert "no quality ranking" in auto.explanation


def test_compare_rejects_an_unavailable_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    with pytest.raises(SelectionError, match="slideshow"):
        plan_selection(
            mode="compare",
            task="image.generate",
            model_ids=["gpt-image-2.6-sunburst", "slideshow"],
            aspect_ratio="1:1",
            resolution="standard",
        )


@pytest.mark.asyncio
async def test_compare_records_each_model_success_and_failure(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    from aicmo.modules.creative.gateway import registry, selection, service

    monkeypatch.setattr(registry, "catalog", _controlled_models)
    # Per-model isolation once the CS-4.3.1 model limit (default 1) is raised.
    monkeypatch.setattr(selection, "MAX_MODELS_PER_REQUEST", 2)
    from tests.creative import reservation_fakes

    reservation_fakes.install(monkeypatch, service)  # fake session: no SQL
    stored: list[str] = []
    audits: list[dict] = []
    costs: list[dict] = []

    async def fake_generate(model, *, prompt, aspect_ratio, resolution):
        if model.model_id == "test-image":
            raise GenerationError("The image provider rejected the request.")
        return GenerationOutput(
            image_bytes=b"png",
            mime="image/png",
            width=1024,
            height=1024,
            cost_cents=4,
            duration_ms=8,
            model=model.model_id,
            provider="openai",
        )

    class Storage:
        name = "local"

        def put(self, *, key, data, content_type):
            stored.append(key)
            assert data == b"png"
            assert content_type == "image/png"
            return StorageRef(backend="local", key=key)

    monkeypatch.setattr(service, "generate_image", fake_generate)

    async def fake_cost(session, **kwargs):
        costs.append(kwargs)

    async def fake_audit(session, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(service, "record_cost", fake_cost)
    monkeypatch.setattr(service, "record_ai_generation", fake_audit)
    monkeypatch.setattr(service, "get_storage_backend", lambda: Storage())

    class Session:
        def add(self, obj):
            return None

        async def flush(self):
            return None

        async def commit(self):
            return None

        async def refresh(self, obj, **_kwargs):  # CS-4.1a: phases lock via with_for_update
            return None

    brand = uuid.uuid4()
    org = uuid.uuid4()
    tenant = SimpleNamespace(organization_id=org, brand_id=brand, user_id="user_1", user_uuid=None)
    job = await service.run_generation(
        cast(AsyncSession, Session()),
        tenant=cast(TenantContext, tenant),
        mode="compare",
        task="image.generate",
        prompt="a red shoe sk-live-secret",
        model_ids=["gpt-image-2.6-sunburst", "test-image"],
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert job.status == "partial"
    assert [row["status"] for row in job.results] == ["succeeded", "failed"]
    assert job.results[0]["storage_key"].startswith(f"gateway/{brand}/{job.id}/gpt-image-2.6-sunburst")
    assert job.results[1]["storage_key"] is None
    assert stored == [job.results[0]["storage_key"]]
    assert len(costs) == 1
    assert costs[0]["provider"] == "openai"
    assert "sk-live" not in str(job.results)
    assert "sk-live" not in str(audits)
    assert audits[0]["metadata"]["providers"] == ["openai", "openai"]
    assert "prompt" not in audits[0]["metadata"]


@pytest.mark.asyncio
async def test_provider_failure_is_not_retried(monkeypatch):
    from aicmo.modules.creative.gateway import executor

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    calls = {"n": 0}

    class Reject:
        async def generate(self, request):
            calls["n"] += 1
            raise RuntimeError("bad key sk-live-secret")

    monkeypatch.setattr(executor, "OpenAIImageGenProvider", lambda: Reject())
    model = next(item for item in catalog() if item.model_id == "gpt-image-2.6-sunburst")
    with pytest.raises(GenerationError, match="rejected"):
        await executor.generate_image(model, prompt="shoe", aspect_ratio="1:1", resolution="standard")
    assert calls["n"] == 1


def test_studio_flag_blocks_gateway(monkeypatch):
    from fastapi import HTTPException

    from aicmo.modules.creative.gateway.router import _require_studio

    monkeypatch.setenv("STUDIO_ENABLED", "false")
    get_settings.cache_clear()
    with pytest.raises(HTTPException) as caught:
        _require_studio()
    assert caught.value.status_code == 409


# =========================================================================
#  CS-4.3.1 — at most one paid model per request (server-side)
# =========================================================================
def test_the_per_request_model_limit_is_one():
    from aicmo.modules.creative.gateway import selection

    assert selection.MAX_MODELS_PER_REQUEST == 1


@pytest.mark.parametrize(
    "model_ids",
    [None, ["gpt-image-2.6-sunburst", "test-image"]],
    ids=["compare-all-available", "compare-two-explicit"],
)
def test_compare_that_would_run_two_paid_models_is_rejected_not_truncated(monkeypatch, model_ids):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    from aicmo.modules.creative.gateway import registry

    monkeypatch.setattr(registry, "catalog", _controlled_models)
    with pytest.raises(SelectionError) as exc:
        plan_selection(
            mode="compare",
            task="image.generate",
            model_ids=model_ids,
            aspect_ratio="1:1",
            resolution="standard",
        )
    message = str(exc.value)
    assert "Compare would run 2 models" in message
    assert "at most 1 model" in message
    assert "Manual with a single model" in message


def test_compare_with_the_single_available_model_is_unchanged(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    plan = plan_selection(
        mode="compare",
        task="image.generate",
        model_ids=None,
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert [m.model_id for m in plan.models] == ["gpt-image-2.6-sunburst"]
    assert "Only one verified model is configured" in plan.explanation


def test_auto_and_manual_still_select_exactly_one_model(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    from aicmo.modules.creative.gateway import registry

    monkeypatch.setattr(registry, "catalog", _controlled_models)
    auto = plan_selection(
        mode="auto",
        task="image.generate",
        model_ids=None,
        aspect_ratio="1:1",
        resolution="standard",
    )
    manual = plan_selection(
        mode="manual",
        task="image.generate",
        model_ids=["test-image"],
        aspect_ratio="1:1",
        resolution="standard",
    )
    assert len(auto.models) == 1 and len(manual.models) == 1
    assert manual.models[0].model_id == "test-image"


@pytest.mark.parametrize(
    ("model_ids", "fragment"),
    [
        ([], "at least 1 item"),
        (["gpt-image-2.6-sunburst", "test-image"], "at most 1 item"),
        (
            ["gpt-image-2.6-sunburst", "gpt-image-2.6-sunburst"],
            "at most 1 item",
        ),  # no silent dedupe
        ([""], "at least 1 character"),
        (["x" * 101], "at most 100 characters"),
    ],
)
def test_request_schema_rejects_unsafe_model_lists(model_ids, fragment):
    from pydantic import ValidationError

    from aicmo.modules.creative.gateway.schemas import GenerateRequest

    with pytest.raises(ValidationError) as exc:
        GenerateRequest(mode="compare", prompt="p", model_ids=model_ids)
    assert fragment in str(exc.value)


@pytest.mark.parametrize("model_ids", [None, ["gpt-image-2.6-sunburst"]])
def test_request_schema_accepts_no_list_or_one_model(model_ids):
    from aicmo.modules.creative.gateway.schemas import GenerateRequest

    assert GenerateRequest(mode="manual", prompt="p", model_ids=model_ids).model_ids == model_ids
