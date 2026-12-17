"""Pure, session-free enumeration of selectable creative variants.

Single source of truth for the variant allowlist shared by the selection write
path (P0-5E.2), the approval binding checks (P0-5E.3), and the read contract
(P0-5E.4A). Enumeration is an EXPLICIT allowlist of known variant-bearing fields
in the generator ``output`` JSONB — depth-1 only, NO recursive traversal, NO
JSONPath, NO client-supplied paths.

Variant keys:
  * ``output.<field>.<index>`` for each allowlisted list field present
  * ``output.primary`` when a scalar ``primary`` string is present

``enumerate_selectable_variants`` additionally resolves, for each key, a
deterministic structural label plus a SAFE human-readable preview: the element
itself when it is a string, or a single allowlisted user-facing copy field
(depth-1) when the element is an object. Anything else yields no preview —
documented, never fabricated, and never an arbitrary object field.

Invariant: ``{v.variant_key for v in enumerate_selectable_variants(o)}`` always
equals ``enumerate_variant_keys(o)`` — the read contract can never disagree with
what selection accepts.
"""

from __future__ import annotations

from aicmo.modules.advisor.creative_recommendation_schemas import SelectableVariantView

# Explicit allowlist of variant-bearing fields in the generator `output` JSONB.
# These are the alternative-copy fields a user picks between (verified in the
# content/ads schemas). NOT every list field (hashtags/keywords are not variants).
_VARIANT_LIST_FIELDS = ("cta_variants", "variants", "hook_variants", "subject_lines")
_PRIMARY_FIELD = "primary"

# Human labels derived DETERMINISTICALLY from the key structure (server-side
# metadata — never fabricated content). The index is rendered 1-based for humans.
_FIELD_LABEL = {
    "cta_variants": "CTA variant",
    "variants": "Variant",
    "hook_variants": "Hook variant",
    "subject_lines": "Subject line",
}
_PRIMARY_LABEL = "Primary"

# For an OBJECT variant element, the ONLY fields we may surface as a preview — an
# explicit allowlist of obviously user-facing copy, tried in priority order.
# Depth-1 lookup only; nothing else about the object is ever exposed.
_PREVIEW_TEXT_KEYS = (
    "hook",
    "headline",
    "primary_text",
    "text",
    "body",
    "caption",
    "title",
    "label",
    "subject",
    "description",
)
_PREVIEW_MAX = 280


def enumerate_variant_keys(output: object) -> set[str]:
    """Return the allowlisted, stable set of selectable variant keys for an
    asset `output`. Depth-1 only; no traversal; no client paths."""
    if not isinstance(output, dict):
        return set()
    keys: set[str] = set()
    for field in _VARIANT_LIST_FIELDS:
        value = output.get(field)
        if isinstance(value, list):
            for i in range(len(value)):
                keys.add(f"output.{field}.{i}")
    if isinstance(output.get(_PRIMARY_FIELD), str):
        keys.add(f"output.{_PRIMARY_FIELD}")
    return keys


def _clip(s: str) -> str:
    s = s.strip()
    return s if len(s) <= _PREVIEW_MAX else s[: _PREVIEW_MAX - 1].rstrip() + "…"


def _preview_of(value: object) -> str | None:
    """A safe, human-readable preview for ONE variant element, or None when no
    safe representation exists. Strings pass through (clipped); objects expose at
    most ONE allowlisted user-facing copy field (depth-1); everything else is
    None — never an arbitrary object field, never recursion."""
    if isinstance(value, str):
        return _clip(value) if value.strip() else None
    if isinstance(value, dict):
        for key in _PREVIEW_TEXT_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return _clip(candidate)
    return None


def enumerate_selectable_variants(output: object) -> list[SelectableVariantView]:
    """The ordered, authoritative selectable-variant set with safe previews.

    Mirrors ``enumerate_variant_keys`` EXACTLY (same allowlist, same depth-1
    rule). Ordering is deterministic: ``primary`` first, then each allowlisted
    list field in declaration order by ascending index."""
    if not isinstance(output, dict):
        return []
    out: list[SelectableVariantView] = []
    if isinstance(output.get(_PRIMARY_FIELD), str):
        out.append(
            SelectableVariantView(
                variant_key=f"output.{_PRIMARY_FIELD}",
                label=_PRIMARY_LABEL,
                preview=_preview_of(output[_PRIMARY_FIELD]),
            )
        )
    for field in _VARIANT_LIST_FIELDS:
        value = output.get(field)
        if not isinstance(value, list):
            continue
        label_base = _FIELD_LABEL[field]
        for i, element in enumerate(value):
            out.append(
                SelectableVariantView(
                    variant_key=f"output.{field}.{i}",
                    label=f"{label_base} {i + 1}",
                    preview=_preview_of(element),
                )
            )
    return out
