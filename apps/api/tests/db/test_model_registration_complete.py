"""P0-4B — authoritative registry completeness.

Fails if any ORM model module is omitted from ``aicmo/db/registry.py``. Detects
omissions by ACTUAL runtime metadata registration (import + mapper registration),
never by scanning source for import statements.

Ground truth = every ``*models*.py`` file on disk under ``aicmo`` that declares a
table. We import each such file and compare the resulting ``Base.metadata`` table
set to the set the registry alone registers. A newly-added model module that
isn't wired into the registry makes ``full - registry`` non-empty → the test
fails with the exact missing tables.

Only model-named modules are imported (not arbitrary packages), so no app
startup / eager-package side effects and no import cycles are introduced.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import aicmo
from aicmo.db.base import Base

_MODEL_SUFFIXES = ("models.py",)  # matches models.py, ops_models.py, *_models.py


def _model_modules_on_disk() -> list[str]:
    root = Path(aicmo.__file__).resolve().parent
    mods: list[str] = []
    for p in root.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        if not p.name.endswith(_MODEL_SUFFIXES):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if "__tablename__" not in text:
            continue
        rel = p.relative_to(root.parent).with_suffix("")
        mods.append(".".join(rel.parts))
    return sorted(mods)


def test_registry_registers_every_model_module() -> None:
    # 1) The registry alone must import without error and register its tables.
    import aicmo.db.registry  # noqa: F401

    registry_tables = set(Base.metadata.tables)

    # 2) Import every on-disk model module; collect the ground-truth table set.
    disk_mods = _model_modules_on_disk()
    for m in disk_mods:
        importlib.import_module(m)  # actual import → registers on Base.metadata
    full_tables = set(Base.metadata.tables)

    # 3) Any table that appeared only after importing beyond the registry means a
    #    model module was omitted from aicmo/db/registry.py.
    missing = full_tables - registry_tables
    assert not missing, (
        "ORM tables not registered via aicmo.db.registry (add their module to the "
        f"registry): {sorted(missing)}"
    )

    # 4) Sanity: the five previously-missing modules' tables are present.
    for t in (
        "connector_metrics",
        "connector_sync_runs",
        "agent_conversations",
        "agent_messages",
        "agent_action_approvals",
        "beliefs",
        "belief_evidence",
        "creative_generation_job",
    ):
        assert t in registry_tables, f"{t} missing from registry metadata"
