"""CS-3 — gateway history list + signed result URLs.

Covers the new surface added for the image MVP:
  * `_job_out` attaches a short-lived signed URL to SUCCEEDED results only;
  * signing failures never turn into a 500 (best-effort preview);
  * the raw storage key is never surfaced as a public URL;
  * `list_jobs` is strictly tenant-scoped and bounds its limit.
Lightweight mocks — no real DB or provider calls (mirrors test_gateway.py).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from aicmo.config import get_settings
from aicmo.modules.creative.gateway import router as gw_router
from aicmo.modules.creative.gateway import service


@pytest.fixture(autouse=True)
def _clear_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _succeeded_row(key: str = "gateway/b/j/gpt-image-2.6-sunburst.png") -> dict:
    return {
        "model_id": "gpt-image-2.6-sunburst", "provider": "openai", "status": "succeeded",
        "error": None, "duration_ms": 12, "cost_cents": 4, "cost_unit": "image",
        "width": 1024, "height": 1024, "mime_type": "image/png",
        "storage_backend": "local", "storage_key": key,
    }


def _failed_row() -> dict:
    return {
        "model_id": "gpt-image-2.6-sunburst", "provider": "openai", "status": "failed",
        "error": "boom", "duration_ms": None, "cost_cents": None, "cost_unit": "image",
        "width": None, "height": None, "mime_type": None,
        "storage_backend": None, "storage_key": None,
    }


class _Backend:
    def signed_url(self, ref, *, expires_s: int = 3600) -> str:
        return f"/api/v1/media/creative?key={ref.key}&exp=1&sig=deadbeef"


def _job(results: list[dict], status: str = "succeeded") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), mode="auto", task="image.generate", status=status,
        explanation="Auto selected OpenAI Images.", results=results,
        error_message=None, created_at=None,
    )


def test_job_out_signs_succeeded_results_only(monkeypatch):
    monkeypatch.setattr(gw_router, "get_storage_backend", lambda: _Backend())
    out = gw_router._job_out(_job([_succeeded_row(), _failed_row()], status="partial"))
    assert out.results[0].image_url is not None
    assert "sig=" in out.results[0].image_url
    assert out.results[1].image_url is None  # failed result → no preview URL


def test_job_out_signing_failure_does_not_raise(monkeypatch):
    class _Boom:
        def signed_url(self, ref, *, expires_s: int = 3600):
            raise RuntimeError("no object-storage credentials")

    monkeypatch.setattr(gw_router, "get_storage_backend", lambda: _Boom())
    out = gw_router._job_out(_job([_succeeded_row()]))
    assert out.results[0].image_url is None  # swallowed, not a 500


def test_signed_url_requires_success_and_a_key(monkeypatch):
    monkeypatch.setattr(gw_router, "get_storage_backend", lambda: _Backend())
    assert gw_router._signed_image_url(_failed_row()) is None
    row = _succeeded_row()
    row["storage_key"] = None
    assert gw_router._signed_image_url(row) is None


@pytest.mark.asyncio
async def test_list_jobs_is_tenant_scoped_and_bounded():
    captured: dict = {}

    class _Result:
        def scalars(self):
            return SimpleNamespace(all=lambda: [])

    class _Session:
        async def execute(self, stmt):
            captured["stmt"] = stmt
            return _Result()

    org, brand = uuid.uuid4(), uuid.uuid4()
    tenant = SimpleNamespace(organization_id=org, brand_id=brand)

    jobs = await service.list_jobs(cast(AsyncSession, _Session()), tenant=tenant, limit=1000)
    assert jobs == []

    sql = str(captured["stmt"].compile(compile_kwargs={"literal_binds": True}))
    flat = sql.replace("-", "")
    assert str(brand).replace("-", "") in flat  # brand filter present
    assert str(org).replace("-", "") in flat  # org filter present
    assert "ORDER BY" in sql.upper()
    assert "LIMIT 100" in sql.upper()  # clamped from 1000 to the max of 100


# --------------------------------------------------------------------------
# CS-3.1.3 — gpt-image-2.6-sunburst model swap + usage/cost accounting.
# --------------------------------------------------------------------------


def test_catalog_image_model_is_sunburst_and_unpriced(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()
    from aicmo.modules.creative.gateway.registry import available_for

    models = available_for("image.generate")
    assert [m.model_id for m in models] == ["gpt-image-2.6-sunburst"]
    # Token-priced model: no fabricated flat cost estimate.
    assert models[0].cost_cents is None
    assert models[0].cost_unit is None


@pytest.mark.asyncio
async def test_retired_gpt_image_1_is_not_selectable_or_executable():
    from aicmo.modules.creative.gateway.executor import GenerationError, generate_image
    from aicmo.modules.creative.gateway.registry import ModelCapability, get_model

    # The retired id is not in the catalog...
    assert get_model("gpt-image-1") is None
    # ...and the executor refuses it even if one is hand-constructed.
    retired = ModelCapability(
        model_id="gpt-image-1", provider="openai", task="image.generate",
        display_name="x", output_kind="generative_image",
        aspect_ratios=("1:1",), resolutions=("standard",), max_duration_s=None,
        supports_reference_image=False, cost_cents=None, cost_unit=None,
        verified=True, unavailable_reason=None,
    )
    with pytest.raises(GenerationError):
        await generate_image(retired, prompt="x", aspect_ratio="1:1", resolution=None)


@pytest.mark.asyncio
async def test_openai_adapter_request_response_and_usage(monkeypatch):
    """Request compatibility + base64 parsing + trusted usage + honest cost,
    with a mocked OpenAI client (no real/paid call)."""
    import base64
    from types import SimpleNamespace

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    get_settings.cache_clear()

    from aicmo.providers.images.base import ImageRenderRequest
    from aicmo.providers.images.openai import _MODEL, OpenAIImageProvider

    assert _MODEL == "gpt-image-2.6-sunburst"

    captured: dict = {}

    class _Images:
        async def generate(self, **kwargs):
            captured.update(kwargs)
            b64 = base64.b64encode(b"\x89PNG-bytes").decode()
            return SimpleNamespace(
                data=[SimpleNamespace(b64_json=b64)],
                usage=SimpleNamespace(total_tokens=321),
            )

    provider = OpenAIImageProvider()
    provider._client = SimpleNamespace(images=_Images())  # type: ignore[attr-defined]

    result = await provider.render(
        ImageRenderRequest(prompt="a cup", aspect_ratio="1:1", quality="standard")
    )

    # Request compatibility with gpt-image-2.6-sunburst.
    assert captured["model"] == "gpt-image-2.6-sunburst"
    assert captured["size"] == "1024x1024"
    assert captured["quality"] == "medium"  # standard→medium (supported for GPT image)
    assert "response_format" not in captured  # unsupported for GPT image models
    # Response parsing + base64 handling.
    assert result.image_bytes == b"\x89PNG-bytes"
    assert result.mime_type == "image/png"
    # Trusted usage captured; cost not fabricated.
    assert result.usage_tokens == 321
    assert result.cost_cents is None
