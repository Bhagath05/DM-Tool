"""P0-4F.17A — provider idempotency key derivation + injection.

Covers the milestone's ten regression cases with STUBBED provider clients only
(no real/paid provider calls, no network, no credentials):

  1. Stable key across retries/restarts (pure function of job id + operation).
  2. Different jobs -> different keys.
  3. Operation isolation ("llm" vs "image") within one job.
  4. Supported provider (OpenAI) receives the expected stable Idempotency-Key.
  5. Unsupported provider (Anthropic) gets NO idempotency header.
  6. Duplicate-response path: a repeat with the same scope sends the same key
     (so a supporting provider dedups) — no duplicate key minted.
  7. Crash-after-success: a fresh scope with the same job id derives the same
     key (the mechanism that makes the provider return the original result).
  8. Ambiguous timeout: a provider error propagates (never a false success),
     and the retry reuses the same key rather than minting a new operation.
  9. Existing behaviour: generation still works, and with NO scope no header is
     attached.
 10. Tenant isolation: keys are derived only from the per-job UUID + operation,
     so two tenants' jobs cannot collide and the key carries no tenant data.
"""

from __future__ import annotations

import base64
import uuid
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from aicmo.llm.idempotency import (
    _KEY_PREFIX,
    generation_idempotency_scope,
    provider_idempotency_key,
)
from aicmo.llm.providers.anthropic import AnthropicProvider
from aicmo.llm.providers.base import LLMMessage
from aicmo.llm.providers.openai import OpenAIProvider
from aicmo.providers.images.base import ImageRenderRequest
from aicmo.providers.images.openai import OpenAIImageProvider


class _Out(BaseModel):
    ok: bool


# ---------------------------------------------------------------------
#  Stub provider clients (capture kwargs; return a minimal valid response).
# ---------------------------------------------------------------------


class _FakeChatCompletions:
    def __init__(self, capture: dict, *, error: Exception | None = None) -> None:
        self._capture = capture
        self._error = error

    async def create(self, **kwargs):
        self._capture.clear()
        self._capture.update(kwargs)
        if self._error is not None:
            raise self._error
        msg = SimpleNamespace(content='{"ok": true}', refusal=None)
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1)
        return SimpleNamespace(choices=[choice], model="gpt-5.6", usage=usage)


def _openai_llm(capture: dict, *, error: Exception | None = None) -> OpenAIProvider:
    prov = OpenAIProvider.__new__(OpenAIProvider)  # bypass __init__ (no real key/client)
    prov._client = SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeChatCompletions(capture, error=error))
    )
    return prov


class _FakeImages:
    def __init__(self, capture: dict) -> None:
        self._capture = capture

    async def generate(self, **kwargs):
        self._capture.clear()
        self._capture.update(kwargs)
        b64 = base64.b64encode(b"PNGDATA").decode()
        return SimpleNamespace(data=[SimpleNamespace(b64_json=b64)])


def _openai_image(capture: dict) -> OpenAIImageProvider:
    prov = OpenAIImageProvider.__new__(OpenAIImageProvider)
    prov._client = SimpleNamespace(images=_FakeImages(capture))
    return prov


class _FakeMessages:
    def __init__(self, capture: dict) -> None:
        self._capture = capture

    async def create(self, **kwargs):
        self._capture.clear()
        self._capture.update(kwargs)
        block = SimpleNamespace(type="tool_use", input={"ok": True})
        usage = SimpleNamespace(input_tokens=1, output_tokens=1)
        return SimpleNamespace(content=[block], model="claude-x", usage=usage)


def _anthropic(capture: dict) -> AnthropicProvider:
    prov = AnthropicProvider.__new__(AnthropicProvider)
    prov._client = SimpleNamespace(messages=_FakeMessages(capture))
    return prov


_MSGS = [LLMMessage(role="user", content="hi")]


# ---------------------------------------------------------------------
#  1-3, 7, 10 — key derivation (pure function)
# ---------------------------------------------------------------------


def test_key_is_stable_across_scopes_same_job():
    """Test 1 & 7: identical key across independent scope entries (= retries /
    worker restarts), because it is a pure function of job id + operation."""
    job = str(uuid.uuid4())
    with generation_idempotency_scope(job):
        k1 = provider_idempotency_key("llm")
    with generation_idempotency_scope(job):
        k2 = provider_idempotency_key("llm")
    assert k1 == k2 and k1 is not None
    assert k1.startswith(_KEY_PREFIX)


def test_different_jobs_different_keys():
    """Test 2."""
    with generation_idempotency_scope(str(uuid.uuid4())):
        a = provider_idempotency_key("llm")
    with generation_idempotency_scope(str(uuid.uuid4())):
        b = provider_idempotency_key("llm")
    assert a != b


def test_operations_isolated_within_one_job():
    """Test 3: a job's LLM and image operations never share a key."""
    job = str(uuid.uuid4())
    with generation_idempotency_scope(job):
        assert provider_idempotency_key("llm") != provider_idempotency_key("image")


def test_no_scope_returns_none():
    """Test 9 (part): outside any generation scope, no key is derived."""
    assert provider_idempotency_key("llm") is None


def test_key_contains_no_sensitive_or_tenant_data():
    """Test 10: the key is only a digest of the job UUID + operation — it does
    not embed the job id verbatim, nor any tenant/prompt/secret material."""
    job = str(uuid.uuid4())
    with generation_idempotency_scope(job):
        key = provider_idempotency_key("llm")
    assert job not in key
    # prefix + 64-hex sha256 digest
    assert len(key) == len(_KEY_PREFIX) + 64


def test_tenant_isolation_distinct_jobs_cannot_collide():
    """Test 10: two tenants' jobs (distinct UUIDs) produce distinct keys for the
    same operation, so one tenant can never reuse another's provider operation."""
    with generation_idempotency_scope(str(uuid.uuid4())):
        t1 = provider_idempotency_key("llm")
    with generation_idempotency_scope(str(uuid.uuid4())):
        t2 = provider_idempotency_key("llm")
    assert t1 != t2


# ---------------------------------------------------------------------
#  4, 6, 9 — OpenAI (supported) attaches the stable header
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_llm_attaches_stable_idempotency_header():
    """Test 4: a verified-supported endpoint receives the expected stable key."""
    job = str(uuid.uuid4())
    cap: dict = {}
    prov = _openai_llm(cap)
    with generation_idempotency_scope(job):
        expected = provider_idempotency_key("llm")
        await prov.generate_structured(
            model="gpt-5.6", system=None, messages=_MSGS, response_schema=_Out
        )
    assert cap["extra_headers"] == {"Idempotency-Key": expected}


@pytest.mark.asyncio
async def test_openai_image_attaches_stable_image_key():
    """Test 4 (image): the image endpoint receives the 'image'-scoped key,
    distinct from the LLM key for the same job."""
    job = str(uuid.uuid4())
    cap: dict = {}
    prov = _openai_image(cap)
    with generation_idempotency_scope(job):
        expected_image = provider_idempotency_key("image")
        expected_llm = provider_idempotency_key("llm")
        await prov.render(ImageRenderRequest(prompt="a poster"))
    assert cap["extra_headers"] == {"Idempotency-Key": expected_image}
    assert cap["extra_headers"]["Idempotency-Key"] != expected_llm


@pytest.mark.asyncio
async def test_openai_repeat_sends_same_key_for_dedup():
    """Test 6: a repeat call under the same scope sends the SAME key, so a
    supporting provider returns the original result (no duplicate key minted)."""
    job = str(uuid.uuid4())
    cap: dict = {}
    prov = _openai_llm(cap)
    with generation_idempotency_scope(job):
        await prov.generate_structured(
            model="gpt-5.6", system=None, messages=_MSGS, response_schema=_Out
        )
        first = cap["extra_headers"]["Idempotency-Key"]
        await prov.generate_structured(
            model="gpt-5.6", system=None, messages=_MSGS, response_schema=_Out
        )
        second = cap["extra_headers"]["Idempotency-Key"]
    assert first == second


@pytest.mark.asyncio
async def test_openai_without_scope_sends_no_header():
    """Test 9: no generation scope -> no idempotency header; generation still
    returns the parsed result."""
    cap: dict = {}
    prov = _openai_llm(cap)
    result = await prov.generate_structured(
        model="gpt-5.6", system=None, messages=_MSGS, response_schema=_Out
    )
    assert cap["extra_headers"] is None
    assert result.data.ok is True


# ---------------------------------------------------------------------
#  5 — unsupported provider adds no idempotency header
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anthropic_adds_no_idempotency_header():
    """Test 5: Anthropic (no official idempotency support) must NOT receive any
    idempotency header, even inside a generation scope."""
    cap: dict = {}
    prov = _anthropic(cap)
    with generation_idempotency_scope(str(uuid.uuid4())):
        await prov.generate_structured(
            model="claude-x", system="sys", messages=_MSGS, response_schema=_Out
        )
    # The Anthropic provider never passes extra_headers at all.
    assert "extra_headers" not in cap or not cap.get("extra_headers")


# ---------------------------------------------------------------------
#  8 — ambiguous timeout never becomes a false success
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_propagates_and_reuses_key_on_retry():
    """Test 8: a provider timeout (the request may have completed) propagates as
    an error — never a false success — and a subsequent attempt reuses the same
    key rather than minting a new logical operation."""
    job = str(uuid.uuid4())
    cap: dict = {}
    failing = _openai_llm(cap, error=TimeoutError("provider timed out"))
    with generation_idempotency_scope(job):
        with pytest.raises(TimeoutError):
            await failing.generate_structured(
                model="gpt-5.6", system=None, messages=_MSGS, response_schema=_Out
            )
        attempt1_key = cap["extra_headers"]["Idempotency-Key"]

    # Retry (fresh scope, same durable job id) — succeeds, same key.
    cap2: dict = {}
    ok = _openai_llm(cap2)
    with generation_idempotency_scope(job):
        result = await ok.generate_structured(
            model="gpt-5.6", system=None, messages=_MSGS, response_schema=_Out
        )
    assert cap2["extra_headers"]["Idempotency-Key"] == attempt1_key
    assert result.data.ok is True
