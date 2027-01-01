"""P0-5E.4A — pure enumeration of selectable creative variants.

These tests pin the server-side derivation that the read contract exposes:
the FULL allowlisted variant set, deterministic labels, SAFE previews, and the
invariant that the selectable set is EXACTLY the set the selection endpoint
validates against. No DB, no session — pure data in, data out.
"""

from __future__ import annotations

import pytest

from aicmo.modules.advisor.creative_variant_enum import (
    _PREVIEW_MAX,
    enumerate_selectable_variants,
    enumerate_variant_keys,
)


# --- Invariant: selectable set == validation set ---------------------------
@pytest.mark.parametrize(
    "output",
    [
        {},
        {"primary": "x"},
        {"cta_variants": ["a", "b", "c"]},
        {"primary": "p", "variants": ["a"], "subject_lines": ["s1", "s2"]},
        {"variants": [{"hook": "h"}, {"angle": "internal"}], "hashtags": ["#x"]},
        {"primary": 5, "cta_variants": []},  # non-string primary / empty list
        {"body": "no variants here"},
        "not-a-dict",
        None,
        42,
        ["a"],
    ],
)
def test_selectable_set_equals_validation_set(output):
    keys = {v.variant_key for v in enumerate_selectable_variants(output)}
    assert keys == enumerate_variant_keys(output)


# --- All supported fields enumerated, deterministic order + 1-based labels --
def test_all_supported_fields_enumerated_in_deterministic_order():
    out = {
        "primary": "P",
        "cta_variants": ["c0", "c1"],
        "variants": ["v0"],
        "hook_variants": ["h0"],
        "subject_lines": ["s0", "s1"],
    }
    sv = enumerate_selectable_variants(out)
    # primary first, then each allowlisted field in declaration order, ascending idx.
    assert [v.variant_key for v in sv] == [
        "output.primary",
        "output.cta_variants.0",
        "output.cta_variants.1",
        "output.variants.0",
        "output.hook_variants.0",
        "output.subject_lines.0",
        "output.subject_lines.1",
    ]
    labels = {v.variant_key: v.label for v in sv}
    assert labels["output.primary"] == "Primary"
    assert labels["output.cta_variants.0"] == "CTA variant 1"  # 1-based
    assert labels["output.cta_variants.1"] == "CTA variant 2"
    assert labels["output.variants.0"] == "Variant 1"
    assert labels["output.hook_variants.0"] == "Hook variant 1"
    assert labels["output.subject_lines.1"] == "Subject line 2"


# --- Preview matches authoritative content (strings) -----------------------
def test_string_element_preview_is_the_exact_content():
    out = {"primary": "Book your free consult", "cta_variants": ["Get a quote", "Call today"]}
    sv = {v.variant_key: v.preview for v in enumerate_selectable_variants(out)}
    assert sv["output.primary"] == "Book your free consult"
    assert sv["output.cta_variants.0"] == "Get a quote"
    assert sv["output.cta_variants.1"] == "Call today"


def test_empty_or_whitespace_string_has_no_preview():
    out = {"cta_variants": ["", "   ", "real"]}
    sv = {v.variant_key: v.preview for v in enumerate_selectable_variants(out)}
    assert sv["output.cta_variants.0"] is None
    assert sv["output.cta_variants.1"] is None
    assert sv["output.cta_variants.2"] == "real"


def test_long_preview_is_clipped():
    long = "x" * (_PREVIEW_MAX + 50)
    out = {"primary": long}
    (v,) = enumerate_selectable_variants(out)
    assert v.preview is not None
    assert len(v.preview) <= _PREVIEW_MAX
    assert v.preview.endswith("…")


# --- Object variant elements (ads): safe, allowlisted preview only ----------
def test_object_element_uses_allowlisted_user_facing_field():
    # Mirrors ads MetaAdVariant {hook, headline} / YouTubeAdHookVariant {hook, angle}.
    out = {
        "variants": [
            {"hook": "Tired of slow service?", "headline": "Fast & friendly"},
            {"headline": "Only this week"},
        ],
        "hook_variants": [{"hook": "First 5 seconds matter", "angle": "curiosity"}],
    }
    sv = {v.variant_key: v.preview for v in enumerate_selectable_variants(out)}
    assert sv["output.variants.0"] == "Tired of slow service?"  # hook wins (priority)
    assert sv["output.variants.1"] == "Only this week"          # headline fallback
    assert sv["output.hook_variants.0"] == "First 5 seconds matter"


def test_object_element_without_allowlisted_field_has_no_preview():
    # Only non-user-facing / internal fields → NO preview (never leak object internals).
    out = {"variants": [{"angle": "internal reasoning", "score": 0.9, "id": "abc"}]}
    (v,) = enumerate_selectable_variants(out)
    assert v.variant_key == "output.variants.0"
    assert v.preview is None  # listed + selectable, but no fabricated/leaked preview


def test_non_string_scalar_element_has_no_preview():
    out = {"variants": [1, 2.5, True, None]}
    previews = [v.preview for v in enumerate_selectable_variants(out)]
    assert previews == [None, None, None, None]
    # ...but all four are still enumerated as selectable keys.
    assert len(enumerate_selectable_variants(out)) == 4


# --- Unsupported / empty structures ----------------------------------------
@pytest.mark.parametrize("output", [None, "x", 42, ["a", "b"], ("t",)])
def test_non_dict_output_is_empty(output):
    assert enumerate_selectable_variants(output) == []


@pytest.mark.parametrize("output", [{}, {"body": "copy"}, {"hashtags": ["#x"], "keywords": ["k"]}])
def test_no_variant_fields_is_empty(output):
    assert enumerate_selectable_variants(output) == []


def test_primary_only_when_string():
    assert enumerate_selectable_variants({"primary": 7}) == []
    assert enumerate_selectable_variants({"primary": {"x": 1}}) == []
    assert [v.variant_key for v in enumerate_selectable_variants({"primary": "ok"})] == ["output.primary"]


def test_unrelated_and_internal_top_level_fields_excluded():
    # hashtags/keywords/secret are NOT variant fields — never enumerated.
    out = {
        "cta_variants": ["Buy"],
        "hashtags": ["#a", "#b"],
        "keywords": ["k1"],
        "internal_prompt": "SYSTEM: do not leak",
        "provider_secret": "sk-xxx",
    }
    sv = enumerate_selectable_variants(out)
    assert [v.variant_key for v in sv] == ["output.cta_variants.0"]
    assert all("secret" not in (v.preview or "") for v in sv)
    assert all("SYSTEM" not in (v.preview or "") for v in sv)
