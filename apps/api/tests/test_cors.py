"""CORS preflight — the Vercel frontend (whose per-deploy origin changes) must
be allowed to call the API; look-alike origins must not. Pins the regime that
unblocked the 'Couldn't load your workspace / Failed to fetch' production bug."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.testclient import TestClient

from aicmo.config import get_settings


def _client() -> TestClient:
    """A minimal app carrying the SAME CORS config main.py applies."""
    settings = get_settings()
    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_origin_regex=settings.cors_origin_regex,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Location", "Retry-After"],
    )

    @app.get("/api/v1/users/me")
    def _me():
        return {"ok": True}

    return TestClient(app)


def _preflight(client: TestClient, origin: str):
    return client.options(
        "/api/v1/users/me",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization,x-organization-id",
        },
    )


def test_vercel_deploy_origin_is_allowed():
    # The exact origin from the production failure screenshot.
    origin = "https://dm-tool-2ilhskuly-dmt-ool.vercel.app"
    r = _preflight(_client(), origin)
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == origin
    assert r.headers.get("access-control-allow-credentials") == "true"


def test_localhost_dev_origin_still_allowed():
    r = _preflight(_client(), "http://localhost:3000")
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_lookalike_origins_are_rejected():
    client = _client()
    for bad in ("https://evil.vercel.app", "https://dm-tool.evil.com"):
        r = _preflight(client, bad)
        # No allow-origin header echoed → browser blocks it.
        assert r.headers.get("access-control-allow-origin") is None, bad


# ---------------------------------------------------------------------------
# CS-4.1b.5.1 (F1) — the REAL app's CORS config (not the replica above) must
# expose the gateway's polling headers to cross-origin browser JS, without
# changing anything else about the CORS regime.
# ---------------------------------------------------------------------------
def _real_app_client() -> TestClient:
    from aicmo.main import app

    return TestClient(app, raise_server_exceptions=False)


def _exposed(response) -> set[str]:
    raw = response.headers.get("access-control-expose-headers") or ""
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def test_real_app_exposes_polling_headers_to_allowed_origins():
    origin = "http://localhost:3000"  # default API_CORS_ORIGINS
    r = _real_app_client().get("/health", headers={"Origin": origin})
    assert r.headers.get("access-control-allow-origin") == origin
    assert r.headers.get("access-control-allow-credentials") == "true"
    assert {"location", "retry-after"} <= _exposed(r)


def test_real_app_vercel_regex_origin_also_gets_the_exposed_headers():
    origin = "https://dm-tool-2ilhskuly-dmt-ool.vercel.app"
    r = _real_app_client().get("/health", headers={"Origin": origin})
    assert r.headers.get("access-control-allow-origin") == origin
    assert {"location", "retry-after"} <= _exposed(r)


def test_real_app_disallowed_origins_still_get_no_allow_origin():
    # Starlette attaches its static "simple" headers (Allow-Credentials — already the
    # case before F1 — and now Expose-Headers) to every response that carries an
    # Origin, but Access-Control-Allow-Origin ONLY for allowed origins. Without it the
    # browser rejects the whole response, so a disallowed origin can read nothing.
    for bad in ("https://evil.vercel.app", "https://dm-tool.evil.com"):
        r = _real_app_client().get("/health", headers={"Origin": bad})
        assert r.headers.get("access-control-allow-origin") is None, bad


def test_real_app_preflight_is_unchanged():
    # Methods, request headers (incl. the CS-4.1b idempotency header) and
    # credentials behave exactly as before the expose_headers addition.
    r = _real_app_client().options(
        "/api/v1/creative/gateway/generations",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,idempotency-key,x-organization-id",
        },
    )
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert r.headers.get("access-control-allow-credentials") == "true"
    assert "POST" in (r.headers.get("access-control-allow-methods") or "")
    allowed = (r.headers.get("access-control-allow-headers") or "").lower()
    assert "idempotency-key" in allowed and "x-organization-id" in allowed
