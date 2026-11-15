"""P0-2 enforcement — production refuses to boot without the token key.

Guarantees that OAuth tokens are always encrypted in production by making
`INTEGRATION_TOKEN_KEY` a required production secret.
"""

from __future__ import annotations

import pytest

from aicmo.config import (
    Settings,
    _is_loopback_host,
    _url_is_missing_or_loopback,
    validate_production_secrets,
)


def _prod_settings(**over) -> Settings:
    base = dict(
        api_env="production",
        session_cookie_secure=True,
        ip_hash_pepper="a-real-pepper",
        media_signing_secret="a-real-media-secret",
        sentry_dsn="https://abc@o1.ingest.sentry.io/1",
        openai_api_key="sk-real",
        llm_default_provider="openai",
        integration_token_key="a-real-fernet-key-44chars-xxxxxxxxxxxxxxxxxx=",
        # A real managed Redis — production's hard dependency for the worker,
        # job queue and cache.
        redis_url="redis://red-abc123:6379/0",
        # A real managed Postgres — production's other hard dependency. The API
        # guard (F1) now refuses to boot on the localhost default, so a valid
        # production config must carry a real DB just like the worker guard.
        database_url="postgresql+psycopg://u:p@prod-db.internal:5432/app",
        # DM Tool's own SMTP transport must be wired (TLS-safe) in production so
        # verification / reset links are actually delivered (not just logged).
        smtp_host="mail.dmtool.internal",
        smtp_from="DM Tool <no-reply@dm.example>",
        smtp_tls="starttls",
    )
    base.update(over)
    return Settings(**base)


def test_prod_requires_integration_token_key():
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(integration_token_key=""))
    assert "INTEGRATION_TOKEN_KEY" in str(exc.value)


def test_prod_requires_smtp_delivery():
    # Production must fail closed when DM Tool's own SMTP transport isn't wired,
    # otherwise verification/reset links only reach the logs.
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(smtp_host=""))
    assert "SMTP" in str(exc.value)


def test_prod_requires_tls_smtp():
    # TLS must not be silently downgraded in production.
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(smtp_tls="none"))
    assert "TLS" in str(exc.value)


def test_prod_passes_with_all_secrets():
    # Should not raise when every required secret (incl. the token key) is set.
    validate_production_secrets(_prod_settings())


def test_prod_refuses_insecure_session_cookie():
    """First-party auth: production MUST issue Secure session cookies. A
    non-Secure cookie can be sent over plaintext HTTP and stolen, so
    validate_production_secrets refuses to boot with SESSION_COOKIE_SECURE=false."""
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(session_cookie_secure=False))
    assert "SESSION_COOKIE_SECURE" in str(exc.value)


# ---------------------------------------------------------------------
#  Worker fail-closed — validate_worker_secrets()
# ---------------------------------------------------------------------


def _worker_prod_settings(**over) -> Settings:
    """Worker prod settings. Both guards now require a real (non-localhost)
    DATABASE_URL, and the shared _prod_settings already defaults to one, so this
    wrapper is just a semantic alias for worker-guard tests (and lets a test
    override the DB to exercise the worker's own DATABASE_URL check)."""
    return _prod_settings(**over)


def test_worker_prod_passes_with_valid_config():
    from aicmo.config import validate_worker_secrets

    validate_worker_secrets(_worker_prod_settings())  # must not raise


def test_worker_prod_requires_integration_token_key():
    from aicmo.config import validate_worker_secrets

    with pytest.raises(SystemExit) as exc:
        validate_worker_secrets(_worker_prod_settings(integration_token_key=""))
    assert "INTEGRATION_TOKEN_KEY" in str(exc.value)


def test_worker_prod_requires_media_signing_secret():
    from aicmo.config import validate_worker_secrets

    with pytest.raises(SystemExit) as exc:
        validate_worker_secrets(_worker_prod_settings(media_signing_secret=""))
    assert "MEDIA_SIGNING_SECRET" in str(exc.value)


def test_worker_prod_requires_redis_url():
    from aicmo.config import validate_worker_secrets

    with pytest.raises(SystemExit) as exc:
        validate_worker_secrets(_worker_prod_settings(redis_url=""))
    assert "REDIS_URL" in str(exc.value)


def test_worker_prod_requires_database_url():
    from aicmo.config import validate_worker_secrets

    with pytest.raises(SystemExit) as exc:
        # localhost DB is rejected in production.
        validate_worker_secrets(
            _worker_prod_settings(
                database_url="postgresql+psycopg://aicmo:aicmo@localhost:5432/aicmo"
            )
        )
    assert "DATABASE_URL" in str(exc.value)


def test_worker_prod_requires_selected_provider_key():
    from aicmo.config import validate_worker_secrets

    # openai default → OPENAI_API_KEY required.
    with pytest.raises(SystemExit) as exc:
        validate_worker_secrets(
            _worker_prod_settings(llm_default_provider="openai", openai_api_key="")
        )
    assert "OPENAI_API_KEY" in str(exc.value)

    # anthropic default → ANTHROPIC_API_KEY required (openai key present is irrelevant).
    with pytest.raises(SystemExit) as exc:
        validate_worker_secrets(
            _worker_prod_settings(
                llm_default_provider="anthropic",
                anthropic_api_key="",
                openai_api_key="sk-real",
            )
        )
    assert "ANTHROPIC_API_KEY" in str(exc.value)


def test_worker_dev_is_noop():
    from aicmo.config import validate_worker_secrets

    # Non-production → no-op even with everything missing.
    validate_worker_secrets(
        _worker_prod_settings(
            api_env="development",
            integration_token_key="",
            media_signing_secret="",
            redis_url="",
            openai_api_key="",
        )
    )


def test_worker_does_not_require_clerk_secrets():
    from aicmo.config import validate_worker_secrets

    # Worker has no HTTP auth — CLERK_* absence must not block it.
    validate_worker_secrets(
        _worker_prod_settings(
            clerk_secret_key="",
            clerk_jwt_issuer="",
            clerk_jwks_url="",
            clerk_jwt_audience="",
        )
    )


def test_worker_does_not_require_ip_hash_pepper():
    from aicmo.config import validate_worker_secrets

    validate_worker_secrets(_worker_prod_settings(ip_hash_pepper=""))


def test_worker_error_logs_names_not_values():
    """The failure message must name the missing variable but never leak the
    value of any secret it *did* receive."""
    from aicmo.config import validate_worker_secrets

    secret = "super-secret-media-value-DO-NOT-LOG"
    with pytest.raises(SystemExit) as exc:
        # media secret is set (real), redis is missing → error names REDIS_URL
        # and must NOT contain the media secret value.
        validate_worker_secrets(_worker_prod_settings(redis_url="", media_signing_secret=secret))
    msg = str(exc.value)
    assert "REDIS_URL" in msg
    assert secret not in msg


def test_dev_is_unaffected():
    # No-op outside production — dev keeps working without the key.
    validate_production_secrets(_prod_settings(api_env="development", integration_token_key=""))


def test_prod_refuses_localhost_redis():
    """P-stab — the exact wild misconfiguration: production with the localhost
    Redis default means a dead queue + no background jobs. Must refuse to boot."""
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(redis_url="redis://localhost:6379/0"))
    assert "REDIS_URL" in str(exc.value)


def test_prod_refuses_empty_redis():
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(redis_url=""))
    assert "REDIS_URL" in str(exc.value)


def test_prod_refuses_loopback_ip_redis():
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(redis_url="redis://127.0.0.1:6379/0"))
    assert "REDIS_URL" in str(exc.value)


def test_dev_allows_localhost_redis():
    """Dev/staging keep the localhost default — the guard is production-only."""
    validate_production_secrets(
        _prod_settings(api_env="development", redis_url="redis://localhost:6379/0")
    )


# ---------------------------------------------------------------------
#  API guard — each always-required secret fails closed (P0-1)
#  The suite above pins INTEGRATION_TOKEN_KEY, SMTP, TLS, session cookie
#  and Redis. These pin the remaining always-required API secrets so a
#  future edit can't silently drop one from the bundle.
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "env_name"),
    [
        ("ip_hash_pepper", "IP_HASH_PEPPER"),
        ("media_signing_secret", "MEDIA_SIGNING_SECRET"),
        ("sentry_dsn", "SENTRY_DSN"),
    ],
)
def test_prod_requires_each_always_required_secret(field, env_name):
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(**{field: ""}))
    assert env_name in str(exc.value)


def test_prod_requires_default_llm_provider_key():
    """The configured default LLM provider's key is mandatory — the Coach and
    every generator call it. Default provider is openai, so OPENAI_API_KEY."""
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(
            _prod_settings(llm_default_provider="openai", openai_api_key="")
        )
    assert "OPENAI_API_KEY" in str(exc.value)


def test_prod_requires_stripe_only_when_billing_live():
    # Billing on + missing Stripe secrets → fail closed, naming both vars.
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(
            _prod_settings(
                billing_live_enabled=True,
                stripe_secret_key="",
                stripe_webhook_secret="",
            )
        )
    msg = str(exc.value)
    assert "STRIPE_SECRET_KEY" in msg and "STRIPE_WEBHOOK_SECRET" in msg


def test_prod_passes_with_billing_live_and_stripe_set():
    # Billing on WITH real Stripe secrets boots cleanly.
    validate_production_secrets(
        _prod_settings(
            billing_live_enabled=True,
            stripe_secret_key="sk_live_real",
            stripe_webhook_secret="whsec_real",
        )
    )


def test_prod_reports_all_missing_secrets_at_once():
    """One boot failure lists every problem, so an operator fixes them in a
    single pass rather than one redeploy per missing var."""
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(ip_hash_pepper="", sentry_dsn=""))
    msg = str(exc.value)
    assert "IP_HASH_PEPPER" in msg and "SENTRY_DSN" in msg


def test_prod_error_names_vars_but_never_leaks_secret_values():
    """SECURITY: the boot-failure message must name the offending variables and
    never echo a secret VALUE. Canary values below must not appear in the error.

    Covers the API guard the way test_worker_error_logs_names_not_values covers
    the worker guard."""
    canary_pepper = "replace_me-PEPPER_CANARY_5x9"  # placeholder token + canary
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(
            _prod_settings(
                ip_hash_pepper=canary_pepper,
                media_signing_secret="MEDIA_CANARY_do_not_leak",
                openai_api_key="sk-OPENAI_CANARY_do_not_leak",
            )
        )
    msg = str(exc.value)
    assert "IP_HASH_PEPPER" in msg  # the failing var is named
    # No secret VALUE — flagged or valid — appears in the boot error:
    assert "PEPPER_CANARY_5x9" not in msg
    assert "MEDIA_CANARY_do_not_leak" not in msg
    assert "sk-OPENAI_CANARY_do_not_leak" not in msg


# ---------------------------------------------------------------------
#  F1 — API guard requires a real production DATABASE_URL.
#  Previously only the WORKER guard checked DATABASE_URL, so a prod API
#  could boot on the aicmo:aicmo@localhost default and only fail at the
#  first query. These pin that the API guard now fails closed too, and
#  never lets production run against a local database.
# ---------------------------------------------------------------------


def test_prod_requires_database_url():
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(database_url=""))
    assert "DATABASE_URL" in str(exc.value)


def test_prod_refuses_localhost_database():
    """The exact silent-fallback case: an unset DATABASE_URL resolves to the
    aicmo:aicmo@localhost default, which must refuse to boot in production."""
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(
            _prod_settings(database_url="postgresql+psycopg://aicmo:aicmo@localhost:5432/aicmo")
        )
    assert "DATABASE_URL" in str(exc.value)


def test_prod_refuses_loopback_ip_database():
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(
            _prod_settings(database_url="postgresql+psycopg://u:p@127.0.0.1:5432/app")
        )
    assert "DATABASE_URL" in str(exc.value)


def test_prod_passes_with_real_database():
    # A real managed Postgres boots cleanly (explicit F1 positive case).
    validate_production_secrets(
        _prod_settings(database_url="postgresql+psycopg://u:p@prod-db.internal:5432/app")
    )


def test_dev_allows_localhost_database():
    """Dev/staging keep the localhost default — the DB guard is production-only."""
    validate_production_secrets(
        _prod_settings(
            api_env="development",
            database_url="postgresql+psycopg://aicmo:aicmo@localhost:5432/aicmo",
        )
    )


def test_prod_db_error_names_var_but_not_connection_string():
    """SECURITY: a bad DATABASE_URL must be reported by NAME, never by echoing
    the connection string (which can carry a password)."""
    canary_dsn = "postgresql+psycopg://user:DB_PASSWORD_CANARY@localhost:5432/app"
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(database_url=canary_dsn))
    msg = str(exc.value)
    assert "DATABASE_URL" in msg
    assert "DB_PASSWORD_CANARY" not in msg
    assert canary_dsn not in msg


# =====================================================================
#  F1-hardening — loopback detection by proper IP parsing (not substring).
#  Covers case-insensitivity + trailing dots, the full 127.0.0.0/8 range,
#  non-canonical numeric IPv4 shorthand (127.1, 32-bit decimal), and IPv6
#  loopback — applied CONSISTENTLY to the API guard, the worker guard, and
#  both DATABASE_URL and REDIS_URL. No DNS resolution is performed.
# =====================================================================

# Hosts that MUST be treated as loopback (fail closed in production).
_LOOPBACK_HOSTS = [
    "localhost",
    "LOCALHOST",  # case-insensitive
    "localhost.",  # trailing dot (FQDN root)
    "LocalHost.",  # case + trailing dot
    "127.0.0.1",
    "127.0.0.2",  # 127.0.0.0/8, not just .0.1
    "127.255.255.254",  # top of the loopback range
    "127.1",  # non-canonical IPv4 shorthand
    "2130706433",  # 32-bit decimal form of 127.0.0.1
    "::1",  # IPv6 loopback
    "[::1]",  # bracketed IPv6 literal
    "0:0:0:0:0:0:0:1",  # fully-expanded IPv6 loopback
]

# Legitimate managed hosts that MUST be preserved (boot normally).
_LEGIT_HOSTS = [
    "prod-db.internal",
    "db.abc123.us-east-1.rds.amazonaws.com",
    "ep-cool-123.us-east-2.aws.neon.tech",
    "my-redis.cache.example-cloud.net",
    "10.0.0.5",  # private, but NOT loopback — must be allowed
    "192.168.1.10",
    "2001:db8::1",  # global IPv6, not loopback
]


def _db_url(host: str) -> str:
    # Bracket a bare IPv6 literal for a valid URL authority.
    h = f"[{host}]" if (":" in host and not host.startswith("[")) else host
    return f"postgresql+psycopg://u:p@{h}:5432/app"


def _redis_url(host: str) -> str:
    h = f"[{host}]" if (":" in host and not host.startswith("[")) else host
    return f"redis://{h}:6379/0"


@pytest.mark.parametrize("host", _LOOPBACK_HOSTS)
def test_is_loopback_host_detects_all_loopback_forms(host):
    assert _is_loopback_host(host) is True


@pytest.mark.parametrize("host", _LEGIT_HOSTS)
def test_is_loopback_host_preserves_managed_hosts(host):
    assert _is_loopback_host(host) is False


def test_is_loopback_host_empty_is_not_loopback():
    # Empty host is handled by the "missing" branch, not the loopback branch.
    assert _is_loopback_host("") is False
    assert _is_loopback_host(None) is False


@pytest.mark.parametrize("host", _LOOPBACK_HOSTS)
def test_url_missing_or_loopback_flags_loopback(host):
    assert _url_is_missing_or_loopback(_db_url(host)) is True


@pytest.mark.parametrize("host", _LEGIT_HOSTS)
def test_url_missing_or_loopback_allows_managed(host):
    assert _url_is_missing_or_loopback(_db_url(host)) is False


def test_url_missing_or_loopback_flags_empty():
    assert _url_is_missing_or_loopback("") is True
    assert _url_is_missing_or_loopback("   ") is True


# ---- API guard (validate_production_secrets) ----


@pytest.mark.parametrize("host", _LOOPBACK_HOSTS)
def test_prod_api_guard_rejects_loopback_database(host):
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(database_url=_db_url(host)))
    assert "DATABASE_URL" in str(exc.value)


@pytest.mark.parametrize("host", _LEGIT_HOSTS)
def test_prod_api_guard_accepts_managed_database(host):
    validate_production_secrets(_prod_settings(database_url=_db_url(host)))  # no raise


@pytest.mark.parametrize("host", ["LOCALHOST", "127.1", "127.0.0.2", "::1"])
def test_prod_api_guard_rejects_loopback_redis(host):
    # The same hardening applies to REDIS_URL (consistency across both URLs).
    with pytest.raises(SystemExit) as exc:
        validate_production_secrets(_prod_settings(redis_url=_redis_url(host)))
    assert "REDIS_URL" in str(exc.value)


# ---- Worker guard (validate_worker_secrets) ----


@pytest.mark.parametrize("host", _LOOPBACK_HOSTS)
def test_worker_guard_rejects_loopback_database(host):
    from aicmo.config import validate_worker_secrets

    with pytest.raises(SystemExit) as exc:
        validate_worker_secrets(_worker_prod_settings(database_url=_db_url(host)))
    assert "DATABASE_URL" in str(exc.value)


@pytest.mark.parametrize("host", _LEGIT_HOSTS)
def test_worker_guard_accepts_managed_database(host):
    from aicmo.config import validate_worker_secrets

    validate_worker_secrets(_worker_prod_settings(database_url=_db_url(host)))  # no raise


# ---- Dev/test behavior preserved (production-only guard) ----


@pytest.mark.parametrize("host", ["LOCALHOST", "127.1", "::1"])
def test_dev_allows_loopback_database(host):
    validate_production_secrets(
        _prod_settings(api_env="development", database_url=_db_url(host))
    )  # no raise — guard is production-only
