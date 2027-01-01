"""Request idempotency for the creative gateway (CS-4.1b.2): key parsing + fingerprint.

Pure functions only — the database (``uq_creative_generation_job_idem``, migration
0093) is the authoritative concurrency mechanism; see ``service.submit_generation``.

* The client sends one key per logical Generate action in ``Idempotency-Key``
  (preferred) or ``X-Idempotency-Key`` (repo convention). Both may be sent only with
  the same value. A key is never truncated, normalised or expired.
* The fingerprint binds a key to the request it was first used with. It is computed
  from the VALIDATED, normalised request — the fields as the gateway actually applies
  them — never from raw client JSON, and never supplied by the client. It follows the
  repo's canonical-JSON + SHA-256 convention (``agent_actions/fingerprint.py``) with an
  explicit version prefix so a future algorithm can coexist with stored v1 values.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from typing import Any

PRIMARY_HEADER = "Idempotency-Key"
COMPAT_HEADER = "X-Idempotency-Key"

# creative_generation_job.idempotency_key is VARCHAR(100). The minimum keeps keys
# from being trivially guessable; a UUIDv4 (36 chars) is the expected client value.
KEY_MIN_LENGTH = 16
KEY_MAX_LENGTH = 100
_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]+")

FINGERPRINT_VERSION = "v1"
# The defaults the gateway applies when a field is omitted (GenerateRequest defaults;
# the service runs `aspect_ratio or "1:1"`), so omitted ≡ explicit default.
DEFAULT_ASPECT_RATIO = "1:1"
DEFAULT_RESOLUTION = "standard"


class IdempotencyKeyError(ValueError):
    """The idempotency header(s) cannot be used. ``code`` is machine-readable."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def resolve_idempotency_key(primary: Sequence[str], compat: Sequence[str]) -> str | None:
    """The request's idempotency key, or ``None`` when neither header is present.

    ``primary`` / ``compat`` are every value received for ``Idempotency-Key`` /
    ``X-Idempotency-Key`` (repeated header lines included). All values must be
    identical, and the key must match the stored column exactly — values are
    validated as received, never trimmed or truncated.
    """
    values = [*primary, *compat]
    if not values:
        return None
    if len(set(values)) > 1:
        raise IdempotencyKeyError(
            f"{PRIMARY_HEADER} and {COMPAT_HEADER} must carry the same value.",
            code="idempotency_key_mismatch",
        )
    key = values[0]
    if not (KEY_MIN_LENGTH <= len(key) <= KEY_MAX_LENGTH) or not _KEY_PATTERN.fullmatch(key):
        raise IdempotencyKeyError(
            f"The idempotency key must be between {KEY_MIN_LENGTH} and {KEY_MAX_LENGTH} "
            "characters, using only letters, digits, '-' or '_'.",
            code="idempotency_key_invalid",
        )
    return key


def _normalise_prompt(prompt: str) -> str:
    """Unicode NFC, line endings unified, outer whitespace removed. Case and inner
    whitespace are preserved: they are what the provider receives."""
    text = unicodedata.normalize("NFC", prompt)
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _effective_model_ids(mode: str, model_ids: Sequence[str] | None) -> list[str] | None:
    """Mirror how ``selection.plan_selection`` uses ``model_ids``: ignored in auto;
    taken as given in manual; an order-insensitive, de-duplicated set in compare
    (empty means "every available model")."""
    if mode == "auto" or not model_ids:
        return None
    if mode == "compare":
        return sorted(set(model_ids))
    return list(model_ids)


def canonical_request(
    *,
    task: str,
    mode: str,
    prompt: str,
    model_ids: Sequence[str] | None,
    aspect_ratio: str | None,
    resolution: str | None,
) -> dict[str, Any]:
    """Every field that determines the generation, normalised. Transport details
    (headers, trace ids, timestamps) and the key itself are deliberately absent."""
    return {
        "task": task,
        "mode": mode,
        "prompt": _normalise_prompt(prompt),
        "model_ids": _effective_model_ids(mode, model_ids),
        "aspect_ratio": aspect_ratio or DEFAULT_ASPECT_RATIO,
        "resolution": resolution or DEFAULT_RESOLUTION,
    }


def request_fingerprint(**fields: Any) -> str:
    """``v1:<sha256 hex>`` (67 chars; the column is VARCHAR(128)) over the canonical
    request. A one-way hash — no prompt text is stored in it."""
    canonical = canonical_request(**fields)
    blob = json.dumps(
        {"v": FINGERPRINT_VERSION, **canonical},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return f"{FINGERPRINT_VERSION}:{hashlib.sha256(blob.encode('utf-8')).hexdigest()}"


def stored_request(**fields: Any) -> dict[str, Any]:
    """The canonical request minus the prompt (already stored in its own column),
    persisted with the job so a future fingerprint version can be recomputed from
    stored data instead of forcing a false conflict on a retry across a deploy."""
    canonical = canonical_request(**fields)
    canonical.pop("prompt")
    return {"fingerprint_version": FINGERPRINT_VERSION, **canonical}


def key_digest(key: str) -> str:
    """Short, non-reversible label for logs — raw keys are never logged."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


__all__ = [
    "COMPAT_HEADER",
    "FINGERPRINT_VERSION",
    "PRIMARY_HEADER",
    "IdempotencyKeyError",
    "canonical_request",
    "key_digest",
    "request_fingerprint",
    "resolve_idempotency_key",
    "stored_request",
]
