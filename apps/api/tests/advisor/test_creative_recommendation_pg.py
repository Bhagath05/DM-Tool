"""P0-5C.1 — creative_recommendation persistence foundation.

Proves the 1:1 extension of advisor_recommendations: unique relationship,
CASCADE deletion (no orphans), the selection-actor invariant, ORM/registry
consistency, AND real org-isolation enforcement on the REAL table through a
NON-SUPERUSER role with FORCE RLS (the bootstrap aicmo role is a superuser and
bypasses RLS). No generation behaviour is touched. Skips when PG is unreachable.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from aicmo.db.session import SessionLocal


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


requires_pg = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


async def _seed_parent(s, tag: str):
    """Create user+org+brand+advisor_recommendation(parent)+generation_job.
    Returns (org, brand, user, advisor_rec_id, job_id)."""
    user, org, brand = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rec, job = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    await s.execute(
        text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
        {"i": user, "c": f"crc{tag}", "e": f"{tag}@cr.local"},
    )
    await s.execute(
        text("INSERT INTO organizations (id, slug, name, owner_user_id) VALUES (:i,:s,:n,:o)"),
        {"i": org, "s": f"cro{tag}", "n": "O", "o": user},
    )
    await s.execute(
        text("INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
             "VALUES (:i,:o,:s,:n,:u)"),
        {"i": brand, "o": org, "s": f"crb{tag}", "n": "B", "u": user},
    )
    await s.execute(
        text("INSERT INTO advisor_recommendations "
             "(id, organization_id, brand_id, user_id, record_type, title, status, "
             " impact_score, confidence, source_surface, source_fingerprint, created_at, updated_at) "
             "VALUES (:i,:o,:b,:u,'recommendation_created','T','not_started',0,0,'test',:fp,:ts,:ts)"),
        {"i": rec, "o": org, "b": brand, "u": str(user), "fp": f"fp-{tag}", "ts": now},
    )
    await s.execute(
        text("INSERT INTO generation_jobs "
             "(id, organization_id, brand_id, created_by_user_id, kind, status, request_payload, "
             " started_at, finished_at) "
             "VALUES (:i,:o,:b,:u,'content','completed','{}'::jsonb,:ts,:ts)"),
        {"i": job, "o": org, "b": brand, "u": user, "ts": now},
    )
    return org, brand, user, rec, job


async def _insert_cr(s, *, org, brand, rec, job, result_id=None, cr_id=None):
    cr_id = cr_id or uuid.uuid4()
    result_id = result_id or uuid.uuid4()
    await s.execute(
        text("INSERT INTO creative_recommendation "
             "(id, organization_id, brand_id, advisor_recommendation_id, generation_job_id, "
             " result_kind, result_id, recommended_variant_key, status) "
             "VALUES (:i,:o,:b,:r,:j,'content',:rid,'output.variants.0','ready')"),
        {"i": cr_id, "o": org, "b": brand, "r": rec, "j": job, "rid": result_id},
    )
    return cr_id


# ---------------------------------------------------------------------
#  Model & relationship tests (superuser session; RLS dormant).
# ---------------------------------------------------------------------


@requires_pg
@pytest.mark.asyncio
async def test_valid_extension_and_unique_relationship():
    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as s:
        org, brand, _user, rec, job = await _seed_parent(s, tag)
        await _insert_cr(s, org=org, brand=brand, rec=rec, job=job)
        await s.commit()
        # Duplicate extension for the same advisor_recommendation → unique violation.
        with pytest.raises(Exception):  # noqa: B017
            await _insert_cr(s, org=org, brand=brand, rec=rec, job=job)
            await s.commit()
        await s.rollback()
        # cleanup
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
        await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_parent_delete_cascades_extension():
    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as s:
        org, brand, _user, rec, job = await _seed_parent(s, tag)
        cr = await _insert_cr(s, org=org, brand=brand, rec=rec, job=job)
        await s.commit()
        # Delete the PARENT recommendation → extension cascades (no orphan).
        await s.execute(text("DELETE FROM advisor_recommendations WHERE id=:r"), {"r": rec})
        await s.commit()
        n = (await s.execute(
            text("SELECT count(*) FROM creative_recommendation WHERE id=:i"), {"i": cr}
        )).scalar_one()
        assert n == 0
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
        await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_job_delete_cascades_extension():
    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as s:
        org, brand, _user, rec, job = await _seed_parent(s, tag)
        cr = await _insert_cr(s, org=org, brand=brand, rec=rec, job=job)
        await s.commit()
        await s.execute(text("DELETE FROM generation_jobs WHERE id=:j"), {"j": job})
        await s.commit()
        n = (await s.execute(
            text("SELECT count(*) FROM creative_recommendation WHERE id=:i"), {"i": cr}
        )).scalar_one()
        assert n == 0
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
        await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_selection_actor_invariant():
    """A selected variant without actor/timestamp violates the CHECK."""
    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as s:
        org, brand, _user, rec, job = await _seed_parent(s, tag)
        with pytest.raises(Exception):  # noqa: B017 — CHECK violation
            await s.execute(
                text("INSERT INTO creative_recommendation "
                     "(id, organization_id, brand_id, advisor_recommendation_id, generation_job_id, "
                     " result_kind, result_id, selected_variant_key, status) "
                     "VALUES (:i,:o,:b,:r,:j,'content',:rid,'output.variants.1','ready')"),
                {"i": uuid.uuid4(), "o": org, "b": brand, "r": rec, "j": job, "rid": uuid.uuid4()},
            )
            await s.commit()
        await s.rollback()
        await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
        await s.commit()


def test_model_registered_and_schema_consistent():
    """The model is in the authoritative registry metadata with the expected shape."""
    import aicmo.db.registry  # noqa: F401 — imports all models
    from aicmo.db.base import Base

    t = Base.metadata.tables["creative_recommendation"]
    assert t.c.organization_id.nullable is False
    assert t.c.brand_id.nullable is False
    assert t.c.advisor_recommendation_id.nullable is False
    assert t.c.generation_job_id.nullable is False
    assert t.c.selected_variant_key.nullable is True  # user selection NULL by default
    # 1:1 extension: advisor_recommendation_id is unique.
    from sqlalchemy import UniqueConstraint

    uniq_cols = {
        tuple(c.name for c in u.columns)
        for u in t.constraints
        if isinstance(u, UniqueConstraint)
    }
    assert ("advisor_recommendation_id",) in uniq_cols
    # creative_recommendation is registered for RLS.
    from aicmo.db import rls
    assert "creative_recommendation" in rls.ORG_SCOPED_TABLES


# ---------------------------------------------------------------------
#  Tenant isolation (non-superuser, FORCE RLS on the real table).
# ---------------------------------------------------------------------


@pytest_asyncio.fixture()
async def rls_cr(monkeypatch):
    from aicmo.db import rls as _rls

    monkeypatch.setattr(_rls, "_flag_on", lambda: True)
    async with SessionLocal() as s:
        await s.execute(text(_rls.FUNCTIONS_SQL))
        oa, ba, _ua, ra, ja = await _seed_parent(s, uuid.uuid4().hex[:8])
        ob, bb, _ub, rb, jb = await _seed_parent(s, uuid.uuid4().hex[:8])
        cra = await _insert_cr(s, org=oa, brand=ba, rec=ra, job=ja)
        crb = await _insert_cr(s, org=ob, brand=bb, rec=rb, job=jb)
        await s.execute(text("ALTER TABLE creative_recommendation ENABLE ROW LEVEL SECURITY"))
        await s.execute(text("ALTER TABLE creative_recommendation FORCE ROW LEVEL SECURITY"))
        await s.execute(text(
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='rlsprobe') "
            "THEN CREATE ROLE rlsprobe LOGIN PASSWORD 'rlsprobe' NOSUPERUSER; END IF; END $$"
        ))
        await s.execute(text("GRANT USAGE ON SCHEMA public TO rlsprobe"))
        await s.execute(text(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON creative_recommendation TO rlsprobe"
        ))
        await s.execute(text(
            "GRANT EXECUTE ON FUNCTION app_current_org(), app_current_user(), app_rls_bypassed() TO rlsprobe"
        ))
        await s.commit()

    ns_dsn = os.environ["TEST_DATABASE_URL"].replace("aicmo:aicmo@", "rlsprobe:rlsprobe@")
    engine = create_async_engine(ns_dsn)
    ns_session = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield {"org_a": oa, "org_b": ob, "rec_a": ra, "job_a": ja, "cr_a": cra, "cr_b": crb,
               "Session": ns_session}
    finally:
        await engine.dispose()
        async with SessionLocal() as s:
            await s.execute(text("ALTER TABLE creative_recommendation NO FORCE ROW LEVEL SECURITY"))
            await s.execute(text("ALTER TABLE creative_recommendation DISABLE ROW LEVEL SECURITY"))
            for org in (oa, ob):
                await s.execute(text("DELETE FROM organizations WHERE id=:o"), {"o": org})
            await s.execute(text("DELETE FROM users WHERE email LIKE '%@cr.local'"))
            await s.execute(text("DROP OWNED BY rlsprobe CASCADE"))
            await s.execute(text("DROP ROLE IF EXISTS rlsprobe"))
            await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_org_reads_only_its_own(rls_cr):
    from aicmo.db import rls as _rls

    async def _ids(org):
        async with rls_cr["Session"]() as s:
            await _rls.set_org_context(s, organization_id=org)
            return {str(r) for r in (await s.execute(
                text("SELECT id FROM creative_recommendation"))).scalars().all()}

    assert await _ids(rls_cr["org_a"]) == {str(rls_cr["cr_a"])}
    assert await _ids(rls_cr["org_b"]) == {str(rls_cr["cr_b"])}


@requires_pg
@pytest.mark.asyncio
async def test_missing_context_fails_closed(rls_cr):
    async with rls_cr["Session"]() as s:
        n = (await s.execute(text("SELECT count(*) FROM creative_recommendation"))).scalar_one()
    assert n == 0


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_insert_rejected(rls_cr):
    """Org A context cannot insert a row owned by org B (WITH CHECK) — an
    independently-supplied foreign org id is rejected."""
    from aicmo.db import rls as _rls

    with pytest.raises(Exception):  # noqa: B017
        async with rls_cr["Session"]() as s:
            await _rls.set_org_context(s, organization_id=rls_cr["org_a"])
            await s.execute(
                text("INSERT INTO creative_recommendation "
                     "(id, organization_id, brand_id, advisor_recommendation_id, generation_job_id, "
                     " result_kind, result_id, status) "
                     "VALUES (:i,:o,:o,:r,:j,'content',:rid,'ready')"),
                {"i": uuid.uuid4(), "o": rls_cr["org_b"], "r": rls_cr["rec_a"],
                 "j": rls_cr["job_a"], "rid": uuid.uuid4()},
            )
            await s.commit()


@requires_pg
@pytest.mark.asyncio
async def test_cross_tenant_update_invisible(rls_cr):
    from aicmo.db import rls as _rls

    async with rls_cr["Session"]() as s:
        await _rls.set_org_context(s, organization_id=rls_cr["org_a"])
        res = await s.execute(
            text("UPDATE creative_recommendation SET status='superseded' WHERE id=:i"),
            {"i": rls_cr["cr_b"]},
        )
        await s.commit()
        assert res.rowcount == 0
    async with SessionLocal() as s:
        st = (await s.execute(
            text("SELECT status FROM creative_recommendation WHERE id=:i"), {"i": rls_cr["cr_b"]}
        )).scalar_one()
    assert st == "ready"


@requires_pg
@pytest.mark.asyncio
async def test_context_is_transaction_local_and_savepoint_preserves(rls_cr):
    from aicmo.db import rls as _rls

    async with rls_cr["Session"]() as s:
        await _rls.set_org_context(s, organization_id=rls_cr["org_a"])
        assert (await s.execute(text("SELECT count(*) FROM creative_recommendation"))).scalar_one() == 1
        # SAVEPOINT rollback must not clear the outer authorized context.
        try:
            async with s.begin_nested():
                await s.execute(text("SELECT 1/0"))
        except Exception:
            pass
        assert (await s.execute(text("SELECT count(*) FROM creative_recommendation"))).scalar_one() == 1
        await s.rollback()  # clears SET LOCAL context
        n = (await s.execute(text("SELECT count(*) FROM creative_recommendation"))).scalar_one()
    assert n == 0
