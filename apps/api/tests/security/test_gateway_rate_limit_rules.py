"""CS-4.3.1 — rate-limit scope classification for the Creative Gateway.

Pure tests of ``middleware.rate_limit._classify`` (no database): only the POST that
starts a gateway generation joins the 60/min ``gen`` bucket; the gateway's history,
status polling and recovery routes stay ``general``; every pre-existing rule is
unchanged for every HTTP method.
"""

from __future__ import annotations

import pytest

from aicmo.middleware import rate_limit as rl

GATEWAY = "/api/v1/creative/gateway/generations"
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")


@pytest.mark.parametrize("path", [GATEWAY, GATEWAY + "/"])
@pytest.mark.parametrize("method", ["POST", "post"])
def test_gateway_generation_post_is_in_the_gen_scope(path, method):
    assert rl._classify(path, method) == "gen"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", GATEWAY),  # history
        ("GET", GATEWAY + "/3f2b8c1e-7d4a-4f6b-9c0e-1a2b3c4d5e6f"),  # status polling
        (
            "POST",
            GATEWAY + "/3f2b8c1e-7d4a-4f6b-9c0e-1a2b3c4d5e6f/recover",
        ),  # never calls the provider
        ("GET", "/api/v1/creative/gateway/models"),
        ("PUT", GATEWAY),
        ("DELETE", GATEWAY),
        ("OPTIONS", GATEWAY),  # CORS preflight
    ],
)
def test_other_gateway_requests_stay_general(method, path):
    assert rl._classify(path, method) == "general"


def test_the_method_rule_is_exact_not_a_prefix():
    assert rl._classify(GATEWAY + "-x", "POST") == "general"
    assert rl._classify(GATEWAY + "/x", "POST") == "general"


# Every rule that existed before CS-4.3.1, with its scope.
_PRE_EXISTING = [
    ("/api/v1/ads/generate", "gen"),
    ("/api/v1/content/generate", "gen"),
    ("/api/v1/visuals/render", "gen"),
    ("/api/v1/visuals/generate", "gen"),
    ("/api/v1/campaigns/generate", "gen"),
    ("/api/v1/opportunities/generate", "gen"),
    ("/api/v1/bundles/generate", "gen"),
    ("/api/v1/coach/generate", "gen"),
    ("/api/v1/landing-pages/public/x", "public"),
    ("/api/v1/leads/public/x", "public"),
    ("/api/v1/leads/capture", "public"),
    ("/api/v1/integrations/oauth/callback", "public"),
    ("/api/v1/security/webhooks/x", "public"),
    ("/api/v1/users/me", "general"),
]


@pytest.mark.parametrize(("path", "scope"), _PRE_EXISTING)
@pytest.mark.parametrize("method", METHODS)
def test_pre_existing_rules_are_unchanged_for_every_method(path, scope, method):
    assert rl._classify(path, method) == scope
    assert rl._classify(path) == scope  # method-less callers keep the old behaviour


@pytest.mark.parametrize("path", ["/health", "/healthz", "/monitoring", "/docs", "/openapi.json"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_exempt_paths_stay_exempt(path, method):
    assert rl._classify(path, method) is None


def test_the_gen_limit_is_the_standard_60_per_minute():
    assert rl._LIMITS_BY_SCOPE == {"gen": 60, "general": 300, "public": 30}
