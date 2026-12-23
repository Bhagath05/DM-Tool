"""CS-4.1b.1 — `uq_creative_generation_job_idem` database guarantees (real Postgres).

Pins what migration 0093 must provide BEFORE any service code relies on it:
catalog shape (unique, partial, valid, no status predicate), NULL keys unrestricted,
per-(organization, brand) uniqueness across every lifecycle state, and that
concurrent inserts can never produce two rows for one key. Skips without Postgres.
No application code path is exercised — rows are written with plain SQL.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

INDEX = "uq_creative_generation_job_idem"


def _pg_reachable() -> bool:
    from tests._dbtest import pg_reachable

    return pg_reachable()


pytestmark = pytest.mark.skipif(not _pg_reachable(), reason="needs real Postgres")


@pytest_asyncio.fixture()
async def tenants():
    """Two orgs; the first has two brands. Yields {(org, brand) labels → ids}."""
    from aicmo.db.session import SessionLocal

    tag = uuid.uuid4().hex[:8]
    user = uuid.uuid4()
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    brand_a1, brand_a2, brand_b1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with SessionLocal() as s:
        await s.execute(
            text("INSERT INTO users (id, clerk_user_id, email) VALUES (:i,:c,:e)"),
            {"i": user, "c": f"c{tag}", "e": f"{tag}@t.local"},
        )
        for org, slug in ((org_a, "a"), (org_b, "b")):
            await s.execute(
                text(
                    "INSERT INTO organizations (id, slug, name, owner_user_id) "
                    "VALUES (:i,:s,'O',:o)"
                ),
                {"i": org, "s": f"o{slug}{tag}", "o": user},
            )
        for brand, org, slug in (
            (brand_a1, org_a, "a1"),
            (brand_a2, org_a, "a2"),
            (brand_b1, org_b, "b1"),
        ):
            await s.execute(
                text(
                    "INSERT INTO brands (id, organization_id, slug, name, created_by_user_id) "
                    "VALUES (:i,:o,:s,'B',:u)"
                ),
                {"i": brand, "o": org, "s": f"b{slug}{tag}", "u": user},
            )
        await s.commit()
    yield {"a1": (org_a, brand_a1), "a2": (org_a, brand_a2), "b1": (org_b, brand_b1)}
    async with SessionLocal() as s:
        for org in (org_a, org_b):
            await s.execute(
                text("DELETE FROM creative_generation_job WHERE organization_id = :o"), {"o": org}
            )
            await s.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
        await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
        await s.commit()


_INSERT = text(
    "INSERT INTO creative_generation_job "
    "(id, organization_id, brand_id, mode, task, status, prompt, idempotency_key, request_fingerprint) "
    "VALUES (:id, :org, :brand, 'auto', 'image.generate', :status, 'p', :key, :fp)"
)
_INSERT_ON_CONFLICT = text(
    "INSERT INTO creative_generation_job "
    "(id, organization_id, brand_id, mode, task, status, prompt, idempotency_key, request_fingerprint) "
    "VALUES (:id, :org, :brand, 'auto', 'image.generate', 'running', 'p', :key, :fp) "
    "ON CONFLICT (organization_id, brand_id, idempotency_key) WHERE idempotency_key IS NOT NULL "
    "DO NOTHING RETURNING id"
)


def _params(scope, key, *, status="running", fp="v1:" + "a" * 64):
    org, brand = scope
    return {"id": uuid.uuid4(), "org": org, "brand": brand, "status": status, "key": key, "fp": fp}


async def _insert(scope, key, **kw):
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        await s.execute(_INSERT, _params(scope, key, **kw))
        await s.commit()


async def _count(scope, key) -> int:
    from aicmo.db.session import SessionLocal

    org, brand = scope
    async with SessionLocal() as s:
        return int(
            (
                await s.execute(
                    text(
                        "SELECT count(*) FROM creative_generation_job "
                        "WHERE organization_id = :o AND brand_id = :b AND idempotency_key = :k"
                    ),
                    {"o": org, "b": brand, "k": key},
                )
            ).scalar_one()
        )


def _key() -> str:
    return str(uuid.uuid4())


# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_index_catalog_is_unique_partial_valid_and_status_free():
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        row = (
            (
                await s.execute(
                    text(
                        "SELECT i.indisunique, i.indisvalid, i.indisready, t.relname AS tbl, am.amname AS am, "
                        "pg_get_expr(i.indpred, i.indrelid) AS pred, "
                        "(SELECT array_agg(pg_get_indexdef(i.indexrelid, g.n, true) ORDER BY g.n) "
                        " FROM generate_series(1, i.indnkeyatts) g(n)) AS cols "
                        "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_class t ON t.oid = i.indrelid JOIN pg_am am ON am.oid = c.relam "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE c.relname = :n AND n.nspname = 'public'"
                    ),
                    {"n": INDEX},
                )
            )
            .mappings()
            .one()
        )
    assert row["indisunique"] and row["indisvalid"] and row["indisready"]
    assert row["tbl"] == "creative_generation_job" and row["am"] == "btree"
    assert list(row["cols"]) == ["organization_id", "brand_id", "idempotency_key"]
    assert row["pred"] == "(idempotency_key IS NOT NULL)"
    assert "status" not in row["pred"]  # covers every lifecycle state


@pytest.mark.asyncio
async def test_columns_are_nullable_varchar_without_default():
    from aicmo.db.session import SessionLocal

    async with SessionLocal() as s:
        rows = (
            (
                await s.execute(
                    text(
                        "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default "
                        "FROM information_schema.columns WHERE table_schema = 'public' "
                        "AND table_name = 'creative_generation_job' "
                        "AND column_name IN ('idempotency_key', 'request_fingerprint')"
                    )
                )
            )
            .mappings()
            .all()
        )
    by_name = {r["column_name"]: r for r in rows}
    assert by_name["idempotency_key"]["character_maximum_length"] == 100
    assert by_name["request_fingerprint"]["character_maximum_length"] == 128
    for r in by_name.values():
        assert r["data_type"] == "character varying"
        assert r["is_nullable"] == "YES" and r["column_default"] is None


@pytest.mark.asyncio
async def test_null_keys_are_unrestricted(tenants):
    for _ in range(3):
        await _insert(tenants["a1"], None, fp=None)


@pytest.mark.asyncio
async def test_distinct_keys_are_accepted(tenants):
    await _insert(tenants["a1"], _key())
    await _insert(tenants["a1"], _key())


@pytest.mark.asyncio
async def test_duplicate_org_brand_key_is_rejected(tenants):
    key = _key()
    await _insert(tenants["a1"], key)
    with pytest.raises(IntegrityError, match=INDEX):
        await _insert(tenants["a1"], key, fp="v1:" + "b" * 64)
    assert await _count(tenants["a1"], key) == 1


@pytest.mark.asyncio
async def test_same_key_in_another_organization_is_allowed(tenants):
    key = _key()
    await _insert(tenants["a1"], key)
    await _insert(tenants["b1"], key)
    assert await _count(tenants["a1"], key) == 1 and await _count(tenants["b1"], key) == 1


@pytest.mark.asyncio
async def test_same_key_in_another_brand_of_the_same_org_is_allowed(tenants):
    key = _key()
    await _insert(tenants["a1"], key)
    await _insert(tenants["a2"], key)
    assert await _count(tenants["a2"], key) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["running", "recovering", "succeeded", "partial", "failed", "outcome_unknown"]
)
async def test_every_lifecycle_state_keeps_the_key_bound(tenants, status):
    key = _key()
    await _insert(tenants["a1"], key, status=status)
    with pytest.raises(IntegrityError, match=INDEX):
        await _insert(tenants["a1"], key, status="running")


@pytest.mark.asyncio
async def test_completing_a_job_does_not_release_its_key(tenants):
    from aicmo.db.session import SessionLocal

    key = _key()
    await _insert(tenants["a1"], key, status="running")
    org, brand = tenants["a1"]
    async with SessionLocal() as s:
        await s.execute(
            text(
                "UPDATE creative_generation_job SET status = 'succeeded' "
                "WHERE organization_id = :o AND brand_id = :b AND idempotency_key = :k"
            ),
            {"o": org, "b": brand, "k": key},
        )
        await s.commit()
    with pytest.raises(IntegrityError, match=INDEX):
        await _insert(tenants["a1"], key)


async def _start_blocked(stmt, params_list, *, returning: bool):
    """Run each statement in its own session/connection as a background task; a
    competing insert blocks inside Postgres until the holder commits or rolls back."""
    from aicmo.db.session import SessionLocal

    async def one(params):
        async with SessionLocal() as s:
            try:
                result = await s.execute(stmt, params)
                rows = list(result.fetchall()) if returning else []
                await s.commit()
                return ("ok", rows)
            except IntegrityError as exc:
                await s.rollback()
                return ("unique_violation", str(exc.orig))

    return [asyncio.create_task(one(p)) for p in params_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("winner_commits", [True, False])
async def test_concurrent_inserts_cannot_create_two_rows(tenants, winner_commits):
    """The holder of an uncommitted keyed row blocks every competing insert of the
    same (org, brand, key). Commit → competitors lose; rollback → exactly one
    competitor wins (no orphan, no duplicate)."""
    from aicmo.db.session import SessionLocal

    key = _key()
    async with SessionLocal() as holder:
        await holder.execute(_INSERT, _params(tenants["a1"], key))
        plain = await _start_blocked(
            _INSERT, [_params(tenants["a1"], key) for _ in range(2)], returning=False
        )
        upsert = await _start_blocked(
            _INSERT_ON_CONFLICT, [_params(tenants["a1"], key) for _ in range(2)], returning=True
        )
        await asyncio.sleep(0.4)
        assert not any(t.done() for t in plain + upsert), "competitors must block on the index"
        if winner_commits:
            await holder.commit()
        else:
            await holder.rollback()
        outcomes = await asyncio.wait_for(asyncio.gather(*plain, *upsert), timeout=15)

    assert await _count(tenants["a1"], key) == 1
    plain_out, upsert_out = outcomes[:2], outcomes[2:]
    if winner_commits:
        assert [o[0] for o in plain_out] == ["unique_violation", "unique_violation"]
        assert upsert_out == [("ok", []), ("ok", [])]  # ON CONFLICT DO NOTHING → no row
    else:
        # The holder rolled back: exactly ONE competitor (whichever reached the index
        # entry first) inserted; every other one lost cleanly.
        winners = [o for o in plain_out if o[0] == "ok"] + [o for o in upsert_out if o[1]]
        assert len(winners) == 1, outcomes


def test_orm_declares_the_same_index():
    from typing import cast

    from sqlalchemy import String, Table

    from aicmo.modules.creative.gateway.models import CreativeGenerationJob

    table = cast(Table, CreativeGenerationJob.__table__)
    index = next(i for i in table.indexes if i.name == INDEX)
    assert index.unique
    assert [c.name for c in index.columns] == ["organization_id", "brand_id", "idempotency_key"]
    assert str(index.dialect_options["postgresql"]["where"]) == "idempotency_key IS NOT NULL"
    for name, length in (("idempotency_key", 100), ("request_fingerprint", 128)):
        column = table.c[name]
        assert column.nullable and cast(String, column.type).length == length
