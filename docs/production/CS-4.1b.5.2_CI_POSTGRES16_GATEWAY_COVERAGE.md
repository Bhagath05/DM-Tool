# CS-4.1b.5.2 — CI Reliability: PostgreSQL 16 Creative Gateway Coverage

| | |
|---|---|
| Branch | `feature/creative-studio-cs3-image-mvp` |
| Base commit | `c0c2f76310a7dc58a0f64a12dcd399718b5a4d25` (FF-6) |
| Scope | CI only: `.github/workflows/security.yml`, plus this report |
| Status | Implemented and verified locally in a CI replica. Committed locally only (not pushed, merged or deployed). **GitHub Actions has NOT run this change.** |

The labels below mean:
- **Local tests passed** — run on this machine.
- **Workflow syntax validated** — the YAML was parsed and diffed structurally.
- **CI run pending** — nothing has executed on GitHub.
- **GitHub Actions verified** — *not* achieved by this milestone.

---

## 1. Original CI coverage gap

The Creative Gateway idempotency guarantees were verified locally on PostgreSQL 16.16 and 17.11 (CS-4.1b.5, CS-4.1b.5.1), but **nothing in CI ran them**. The guarantees in question:
- One job and one provider call per scoped key.
- The unique partial index.
- Tenant and brand isolation.
- Durable recovery.

These were verified against the current files at `c0c2f76`, not taken from the earlier audit:
- The only PostgreSQL-backed CI job (`tenant-invariants`) selects an **explicit allow-list** of test paths, and `tests/creative` is not on it.
- **The exclusion isn't deliberate.** The allow-list was last edited in `a1c17bf` on 2026-12-05. The gateway idempotency tests arrived later (CS-4.1a onward) and were never added.
- **No other job runs pytest at all.** The remaining jobs are scanners. So, before this change, `tests/creative` ran nowhere in CI.
- **The PG-backed gateway tests self-skip when PostgreSQL is unreachable.** Demonstrated in the local CI replica: with the test DB unreachable, the gateway selection **exits 0, with 85 passed and 64 skipped**. Merely adding the tests would leave a silent-green risk, so a skip guard is required.

## 2. Existing workflow architecture

There is one workflow, `.github/workflows/security.yml` ("Security"). It triggers on push and pull_request to `main` / `develop`, plus a daily schedule.

| Job | Purpose | DB |
|---|---|---|
| `gitleaks` | secret scan | — |
| `python-security` | pip-audit + bandit | — |
| `node-security` | pnpm audit | — |
| `semgrep` | OWASP / framework static analysis | — |
| `tenant-invariants` ("Backend integration (tenancy, Business DNA, async generation)") | PG + Redis integration tests | **`postgres:16`** service + `redis:7` |

`tenant-invariants`, before this change, ran these steps in order:
1. checkout
2. setup-python 3.12
3. `pip install uv`
4. `uv sync --frozen`
5. **`uv run alembic upgrade head`**
6. `uv run pytest <allow-list> -v --junitxml=backend-junit.xml`
7. JUnit guard failing if `test_strategist_generate_tenant_isolation_real_pg` was skipped (`if: always()`)
8. artifact upload

Its env block sets:
- `DATABASE_URL` and `TEST_DATABASE_URL` to a password-less DSN, with `PGPASSWORD` supplying the password.
- `REDIS_URL` and `TEST_REDIS_URL`.
- `JOBS_ENABLED`, `AUTH_MODE=demo` and `API_ENV=development`.

**Why the gateway tests can run in this job unchanged:**
- They take their DSN from `TEST_DATABASE_URL` (`tests/_dbtest.py`). Libpq honours `PGPASSWORD`, so the password-less DSN works under the image's SCRAM auth. This was verified locally.
- They use no role or DSN rewriting.
- They set the OpenAI key and `STUDIO_ENABLED` per test with `monkeypatch`.
- The default `API_CORS_ORIGINS` (`http://localhost:3000`) is the origin the F1 CORS contract test uses.
- No new environment variable, secret or service is needed.

## 3. Exact modification

The only file changed is `.github/workflows/security.yml`.

1. **Test selection.** Six explicit files were appended to the existing pytest command. It's the same step, the same session and the same JUnit file, and the existing paths are unchanged and in the same order:
   ```
   tests/creative/test_gateway.py
   tests/creative/test_gateway_cs3.py
   tests/creative/test_gateway_cs41a.py
   tests/creative/test_gateway_idempotency_service.py
   tests/creative/test_gateway_idempotency_index_pg.py
   tests/creative/test_gateway_api_contract.py
   ```
   These are explicit files, not `tests/creative`, which would pull in unrelated design, video and composer suites. They're also not a glob, which keeps the selection deterministic.

2. **New step: "Assert the Creative Gateway PostgreSQL tests executed (fail if skipped)".** It is placed after the existing strategist guard, uses `if: ${{ always() }}`, and follows the same pattern. It fails the job if any of the following holds:
   - `backend-junit.xml` is missing;
   - any of the 4 PG-backed modules is absent from the report (`test_gateway_idempotency_index_pg`, `test_gateway_idempotency_service`, `test_gateway_api_contract`, `test_gateway_cs41a`);
   - **any** gateway test was skipped;
   - any gateway test failed or errored.

3. **Comments.** The job and step comments now mention the gateway coverage.

**Unchanged** (structural diff against HEAD in §7):
- The job id and **job name**, so a required-status-check name tied to it is unaffected.
- `runs-on`, `timeout-minutes` (20), `defaults` and the env block.
- Both services, including the **`postgres:16`** image.
- The migration step, the existing guard and the artifact upload.
- The other four jobs, the triggers and the permissions.

No application code, migration, secret, deployment or production setting was touched. **No production changes and no paid provider calls occurred.** The gateway tests use fake or scripted providers, and the replica ran with no provider keys (no `.env`, and `env -i`).

## 4. Tests added to CI

149 tests in total.

| Module | Tests | Covers |
|---|---|---|
| `test_gateway_idempotency_index_pg` | 17 | **Schema verification of migration 0093 against the migrated DB**: index catalog (unique, partial, valid), column types and defaults, null and distinct keys, duplicates rejected per org/brand, cross-org and cross-brand keys allowed, keys stay bound across every lifecycle state, **concurrent inserts can't create two rows**, ORM declares the same index |
| `test_gateway_idempotency_service` | 62 | Service and HTTP idempotency: claim/replay, concurrent submissions → exactly one job and one provider call, same key from another user → 409, **org/brand scoping**, cross-org/cross-brand invisibility, keyless behaviour unchanged |
| `test_gateway_api_contract` | 16 | 201/200/202 contract, `Location`/`Retry-After`, error shapes, **tenant-scoped polling URL**, the F1 real-202 CORS expose-headers check |
| `test_gateway_cs41a` | 31 | Durable recovery, bounded retries, PG concurrent executors start one provider call |
| `test_gateway`, `test_gateway_cs3` | 16 + 7 | Gateway routing and registry unit tests, no DB needed |

Migration coverage in CI is the existing `alembic upgrade head` step, which now includes 0093, plus the 0093 catalog and ORM assertions above.

## 5. PostgreSQL version

The job stays on **PostgreSQL 16** (the `postgres:16` service image is unchanged). There is no PG 17 coverage in CI, before or after; PG 17.11 was verified locally only, in CS-4.1b.5 and CS-4.1b.5.1.

## 6. Local verification results (local tests passed)

**Replica setup.** All of it was disposable and torn down afterwards.
- **PostgreSQL 16.16** (Homebrew) with **SCRAM-SHA-256 password auth**, like the `postgres:16` image. Password-less connections are rejected, and `PGPASSWORD` is accepted.
- Redis on a throwaway instance.
- A clean **`git archive HEAD`** export, so there is no `.env`, as in CI. `aicmo` was confirmed to load from the export.
- Every command ran under `env -i` with **only** the job's env block.

**Steps.** The job's own `run:` steps were **extracted from the modified YAML and executed in order** with `bash -e`, honouring `if: always()`.

| Check | Result |
|---|---|
| `alembic upgrade head` (fresh DB) | exit 0; applied through `0093_creative_job_idempotency` |
| `alembic current` / `alembic check` | `0093_creative_job_idempotency (head)` / "No new upgrade operations detected" (**no drift**) |
| Baseline: the job's **current** pytest command | **278 passed, 1 skipped** (the skip is `test_real_provider_smoke`, which needs a real provider key and skips by design); 8.9 s test time |
| Gateway selection alone | **149 passed, 0 skipped**; 9.2 s; all 6 modules present |
| **Modified job, end to end** (fresh DB, empty Redis) | migrations OK; pytest **427 passed, 1 skipped** (= 278 + 149, same single skip); strategist guard OK; **gateway guard: "149 Creative Gateway tests in 6 modules executed and passed, none skipped"**; job SUCCESS |
| Tenant-invariant suites still execute | yes: `tests/tenancy`, `tests/business_dna`, `tests/generation`, `tests/queue`, `tests/security` and the model-registration test are all in the 427, and the strategist guard passed |

**Failure propagation,** run through the same YAML-driven runner with the JUnit file deleted before each scenario:

| Scenario | pytest step | Guards | Job |
|---|---|---|---|
| A — test DB unreachable (`TEST_DATABASE_URL` → closed port; migrations OK) | **exit 0: 236 passed, 192 skipped** (the silent green) | strategist guard exit 1; **gateway guard exit 1: "64 Creative Gateway test(s) SKIPPED — PostgreSQL not wired in CI"**, listing them | **FAILED** |
| B — one gateway test genuinely fails (injected into the scratch export only) | **exit 1**: 1 failed, 426 passed | gateway guard exit 1: "1 Creative Gateway test(s) did not pass" | **FAILED** |

The guard was also tested on its own:
- On a valid report it passes (exit 0).
- On the **baseline** report it fails (exit 1, "modules missing"), because the gateway tests weren't selected.
- With no report it fails (exit 1, "backend-junit.xml missing").

**Local deviations from GitHub Actions** (why this is a replica, not CI):

| Area | Local replica | GitHub Actions |
|---|---|---|
| PostgreSQL port | **5626** (5432 is taken by a separate local PostgreSQL 18 install, left untouched) | 5432 |
| Postgres build | Homebrew **16.16**, C locale | `postgres:16` image (current 16.x), en_US.utf8 |
| Redis | Homebrew 8.10.1 | `redis:7` |
| Host OS | macOS | `ubuntu-latest` |
| Python environment | the local venv's Python 3.12, invoked as `python -m pytest` / `python -m alembic` | `uv sync --frozen` env via `uv run` |

On the Python environment: the venv's `pytest`/`alembic` entry scripts have stale shebangs pointing at an old `~/Desktop` venv, so they weren't used. Exact equivalence of the local venv to `uv.lock` was not verified.

## 7. Workflow syntax validation (workflow syntax validated)

- **Parsing:** PyYAML parses the file.
- **Structural diff against HEAD:**
  - Triggers, permissions and the workflow name are identical.
  - The job ids are identical.
  - `gitleaks`, `python-security`, `node-security` and `semgrep` are **identical**.
  - In `tenant-invariants`, `name`, `runs-on`, `timeout-minutes`, `defaults`, `env` and `services` are **identical** (`postgres:16`, `redis:7`).
  - Steps went from 8 to 9. **One step was added** and **one changed**, by appended args only: nothing removed, and the existing args are in the original order.
- **Embedded scripts:** both embedded Python guard scripts were extracted from the YAML and **compile**.
- **Guard identity:** the embedded gateway guard is byte-identical to the guard tested in the four cases above, apart from its two header comment lines and the trailing newline.
- **Not done:** `actionlint` / `yamllint` aren't installed, and installing them would be a download, so no GitHub-schema-level lint was run.

### Report-validation logic review (final review)

The guard identifies gateway tests by JUnit `classname`, which derives from pytest's rootdir.
- The replica ran with `rootdir: apps/api` and `configfile: pyproject.toml`. pytest 9 uses `pyproject.toml` as the root marker even without a `[tool.pytest]` table.
- CI installs the **same pytest 9.0.3** (and pytest-asyncio 1.3.0) from `uv.lock`, in the same `apps/api` working directory with the same `pyproject.toml`.
- So CI produces the same `tests.creative.test_gateway…` classnames. There's no false-positive risk from a rootdir difference.

The guard **extracted from the YAML** was also run against a throwaway project with the same layout:

| Case | pytest exit | Guard exit | Verdict |
|---|---|---|---|
| Control: 4 required modules pass | 0 | 0 | correct |
| Import error in a required module | 2 | 1 ("modules missing") | caught; pytest's collection-error row has an empty classname, so it is never counted as a passing gateway test |
| Class-based tests (4-part classname) | 0 | 0 | module detection handles `module.Class` |
| Teardown error | 1 | 1 ("did not pass") | caught |
| Required module present but all skipped | 0 | 1 ("SKIPPED") | caught |
| Skip outside the gateway prefix | 0 | 0 | correctly out of scope |
| `xfail` in a gateway test | 0 | **1** (reported as "SKIPPED") | strict; see limitation 7 |

No false negative was found. No implementation change was needed.

## 8. Expected runtime impact

- **Locally:** pytest test time went from 8.9 s to 15.4 s (**+6.5 s**), and the pytest step's wall time from about 12 s to 19.1 s. The new guard step takes about 0.1 s.
- **On a GitHub-hosted runner:** expect roughly **+15–40 s**. That's an estimate; it hasn't been measured on GitHub.
- **No new cost:** no new service, image pull, dependency install or secret.
- The 20-minute job timeout is unaffected.

## 9. CI verification still pending (CI run pending)

**GitHub Actions has not executed this change.** The workflow only triggers on push or pull_request to `main` / `develop`, or on the daily schedule. This feature branch is 8 commits ahead of `origin` and has not been pushed, and nothing was pushed to trigger CI.

Actual verification needs a PR to `main`/`develop`, or a merge, after approval. It is complete when **both** of these appear in the Actions log:
- the job's pytest step lists the six `tests/creative/test_gateway*` modules;
- the new step prints `OK: 149 Creative Gateway tests in 6 modules executed and passed, none skipped`.

## 10. Remaining limitations

1. **The explicit file list doesn't pick up new gateway test files automatically.** The guard requires the four known PG modules, but it can't detect a new, unlisted `test_gateway_*.py`. New gateway test files must be added to the list.
2. **Other suites still outside CI:**
   - the non-gateway `tests/creative` suites;
   - `tests/test_cors.py`, the F1 real-app CORS tests (the PG-backed F1 test *is* included, via the contract module);
   - the backend suite as a whole, since no CI job runs all of `tests/`.

   These were left out deliberately, because the instruction was not to broaden to unrelated suites.
3. **No CI schema-drift gate.** `alembic check` reported no drift locally on PG16, but it isn't a CI step. Adding it would be a new global gate beyond this milestone.
4. **No PG 17 CI coverage**, before or after.
5. **Local replica deviations** (§6): the real proof is the first GitHub Actions run.
6. **Local environment notes**, not repository issues:
   - The venv's entry-point shebangs point at the stale `~/Desktop/ai-cmo` venv. Earlier milestones' `./.venv/bin/alembic` runs still loaded the repo's own code, because `alembic.ini` has `prepend_sys_path = .`.
   - My first attempt to start the replica on 5432 collided with a separate local PostgreSQL 18. One password-less probe connection as `aicmo` was refused by it. That server was otherwise not touched.
7. **`xfail` counts as a skip.** JUnit records `xfail` as `<skipped>`, so a future `xfail` in a gateway file would fail the job, with a "SKIPPED — PostgreSQL not wired in CI" message that would be misleading for that case. No gateway test uses `xfail` today. The strictness is deliberate: it can produce a false failure, never a false pass.
8. **The DB-free modules aren't required by the guard.** `test_gateway.py` and `test_gateway_cs3.py` (no DB, so they cannot self-skip) aren't in the guard's required set. Removing them from the pytest path list would not be caught by the guard; it would only show in the workflow diff.
9. **No minimum test count.** The guard checks modules are present and that nothing is skipped or failing, but a drop in test count (for example, deleted tests) would not fail it.
