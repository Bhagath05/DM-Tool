"""F2 — interactive API docs + OpenAPI schema are disabled in production.

/docs, /redoc and /openapi.json expose the full API surface, so production must
not serve them. Dev/staging keep them for developer convenience. These pin both
the pure decision (`_docs_urls_for_env`) and the end-to-end effect: in the real
app (dev/test) the schema is served, and with the production URLs the routes are
unregistered entirely (404, not a hidden 200).
"""

from __future__ import annotations

from fastapi import FastAPI
from starlette.testclient import TestClient

from aicmo.main import _docs_urls_for_env, app

# ---------------------------------------------------------------------
#  Pure decision — _docs_urls_for_env(api_env)
# ---------------------------------------------------------------------


def test_production_disables_all_three_doc_urls():
    urls = _docs_urls_for_env("production")
    assert urls == {"docs_url": None, "redoc_url": None, "openapi_url": None}


def test_development_enables_doc_urls():
    urls = _docs_urls_for_env("development")
    assert urls == {
        "docs_url": "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
    }


def test_staging_keeps_doc_urls():
    # Only "production" is special; staging/test keep docs for debugging.
    assert _docs_urls_for_env("staging")["openapi_url"] == "/openapi.json"


# ---------------------------------------------------------------------
#  Real app — dev/test env (conftest pins API_ENV=development) serves docs.
#  TestClient is used WITHOUT its context manager so the app lifespan
#  (DB/Redis) never runs — routing is independent of startup.
# ---------------------------------------------------------------------


def test_real_app_serves_openapi_schema_in_dev():
    resp = TestClient(app).get("/openapi.json")
    assert resp.status_code == 200
    assert resp.json()["info"]["title"] == "AI-CMO API"


def test_real_app_serves_docs_in_dev():
    assert TestClient(app).get("/docs").status_code == 200


# ---------------------------------------------------------------------
#  Production wiring — passing the production URLs unregisters the routes.
#  A normal API route still works; only the docs/schema are gone.
# ---------------------------------------------------------------------


def _prod_docs_app() -> FastAPI:
    prod = FastAPI(title="prod", **_docs_urls_for_env("production"))

    @prod.get("/api/v1/health")
    def _health():
        return {"ok": True}

    return prod


def test_production_openapi_schema_not_served():
    client = TestClient(_prod_docs_app())
    assert client.get("/openapi.json").status_code == 404


def test_production_docs_and_redoc_not_served():
    client = TestClient(_prod_docs_app())
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404


def test_production_api_routes_still_work():
    # Disabling docs must not take down the actual API.
    client = TestClient(_prod_docs_app())
    assert client.get("/api/v1/health").status_code == 200
