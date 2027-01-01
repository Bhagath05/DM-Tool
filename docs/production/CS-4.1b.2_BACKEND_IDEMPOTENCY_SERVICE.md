# CS-4.1b.2 — Backend Idempotency Service

| Field | Value |
|---|---|
| Milestone | CS-4.1b.2 — backend idempotency service (local; **not committed, not pushed, not deployed**) |
| Branch / HEAD | `feature/creative-studio-cs3-image-mvp` @ `ce0c06069e6c64850d6d50fa30c97abba5950f01` (unchanged) |
| Builds on | CS-4.1a (`5ad0139`) recovery state machine — **unchanged**; CS-4.1b.1 (`ce0c060`) migration 0093 — **used as-is, no new migration** |
| Design | `docs/production/CS-4.1b.0_SERVER_SIDE_IDEMPOTENCY_DESIGN.md` (untracked) and the CS-4.1b.1 report |
| Paid provider calls | **None** — every provider call in tests is a fake |
| PostgreSQL verified | **17.11 only** (local, disposable). PG 16 **pending**. CI **not run** |

Evidence labels: **[implemented]**, **[locally tested]** (this machine, disposable PG 17.11),
**[externally verified]** — *nothing in this milestone is externally verified* (no CI run, no
PG 16, no deployed environment).

---

## 1. Implementation summary

**[implemented]** A request carrying an idempotency key now maps to **at most one**
`creative_generation_job` per (organization, brand, key):

* The **first** request atomically claims the key with
  `INSERT … ON CONFLICT DO NOTHING RETURNING` against `uq_creative_generation_job_idem`, commits
  T0 and runs the existing CS-4.1a flow.
* **Every other** request — retried, concurrent, or long after completion — is handed the
  existing job **read-only**. It is never re-executed, restarted or recovered, so the provider is
  never called again.
* A request with the same key but a different request fingerprint, or from a different user,
  is refused with a generic conflict.
* Requests **without** a key behave exactly as before.

**Scope boundary.** The required-behaviour table (400/201/202/200/409) can only be expressed at
the HTTP layer. I therefore made the **minimum router wiring** needed:

* read the two headers;
* map service outcomes to status codes.

The remaining API-contract work is deferred to CS-4.1b.3 (§10).

## 2. Files changed

| File | Change |
|---|---|
| `apps/api/aicmo/modules/creative/gateway/idempotency.py` | **New.** Pure functions: `resolve_idempotency_key`, `canonical_request`, `request_fingerprint`, `stored_request`, `key_digest`, `IdempotencyKeyError`. |
| `apps/api/aicmo/modules/creative/gateway/service.py` | `submit_generation` (create-or-replay), `_find_keyed_job`, `_insert_keyed_job`, `_replay_or_conflict`, `IdempotencyConflictError`, `GenerationSubmission`. `run_generation` refactored only by extracting `_execute_job` / `_job_params`; its keyless behaviour is unchanged. CS-4.1a's phases, locks, capture and recovery code are untouched. |
| `apps/api/aicmo/modules/creative/gateway/router.py` | `POST /creative/gateway/generations` reads `Idempotency-Key` / `X-Idempotency-Key`, calls `submit_generation`, maps 400/200/202/409, and documents those responses in OpenAPI. |
| `apps/api/tests/creative/test_gateway_idempotency_service.py` | **New.** 62 tests (§7). |
| `docs/production/CS-4.1b.2_BACKEND_IDEMPOTENCY_SERVICE.md` | This report. |

No migration, model, schema (`schemas.py`), frontend, configuration or dependency change.

## 3. Request normalization and fingerprinting

**[implemented, locally tested]** This follows the repo convention in
`aicmo/modules/agent_actions/fingerprint.py`: canonical JSON over the **validated** server-side
input, `json.dumps(…, sort_keys=True, separators=(",", ":"), default=str)`, then SHA-256. The
only addition is an explicit version tag.

```
request_fingerprint = "v1:" + sha256(canonical_json({"v": "v1", **canonical_request}))   # 67 chars ≤ VARCHAR(128)
```

| Field | Normalization (mirrors how the gateway actually applies it) |
|---|---|
| `task` | as validated |
| `mode` | as validated (`auto` / `manual` / `compare`) |
| `prompt` | Unicode NFC; `\r\n` / `\r` → `\n`; outer whitespace stripped. **Case and inner whitespace preserved** (that is what the provider receives) |
| `model_ids` | `auto` → `null` (`plan_selection` ignores it); `manual` → as given; `compare` → sorted, de-duplicated set; empty → `null` |
| `aspect_ratio` | `None` → `"1:1"` (the effective default the service applies) |
| `resolution` | `None` → `"standard"` (the schema default) |

* **Excluded:** headers, trace and request ids, timestamps, the tenant scope (that is the index
  scope instead) and the key itself.
* **No raw prompt is stored** by this mechanism. The fingerprint is a one-way hash, and
  `params["request"]` holds the canonical request **minus the prompt**, which already lives in
  its own column, together with `fingerprint_version`. That lets a future v2 be recomputed from
  stored data.
* **Version handling today:** only `v1` exists, and fingerprints are compared exactly. A future
  version must add recomputation from `params["request"]` + `prompt` before it changes the
  algorithm (§9).

## 4. Atomic insertion and concurrency

**[implemented, locally tested on real PG 17.11]** The flow in `service.submit_generation`:

```
key absent      → run_generation(...) unchanged (201)
key present     → fingerprint F
  1. read-first:  SELECT job WHERE org, brand, key  (params deferred)
                  found → replay-or-conflict           (no plan, no insert, no provider)
  2. plan_selection(...)                              (SelectionError → 409, nothing persisted)
  3. INSERT … ON CONFLICT (organization_id, brand_id, idempotency_key)
             WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING id
     COMMIT  (T0 — before any provider call)
       returned id → owner: load job, CS-4.1a execution (T1 claim … finalize) → 201
       no row      → SELECT the winner (new statement, so it sees the committed row)
                       found → replay-or-conflict
                       gone  → retry 3/4 (bounded: _CLAIM_ATTEMPTS = 3, then error)
```

* **The unique index is the only correctness mechanism.** There are no in-process locks,
  dictionaries or advisory locks. Step 1 is a plain read: it lets a retry be answered from the
  stored job even if the model catalog has changed since. It cannot create a race, because
  step 3 still arbitrates.
* **Concurrency:** under PostgreSQL's default READ COMMITTED isolation (used by the app; no
  override exists), a competing `INSERT` blocks on the in-flight index entry. If the winner
  commits, the loser gets `DO NOTHING` and reads the row. If the winner rolls back, one
  contender inserts instead.
* **`ON CONFLICT` never returns the existing row.** The code always re-reads it, and handles the
  row having vanished, for example after a brand deletion.
* **No transaction is held during the provider call.** T0 commits before CS-4.1a's T1, exactly
  as in the keyless path.
* **Fail-closed:** if the index is missing, `ON CONFLICT` inference raises *"no unique or
  exclusion constraint matching the ON CONFLICT specification"*. Keyed requests then fail
  instead of duplicating. This was verified by dropping the index (§7.3).
* **Multi-process safe:** all coordination is in PostgreSQL, so the design behaves the same
  across API replicas. Locally this was proven with concurrent sessions on separate connections.
  Multiple physical API processes were **not** run.

## 5. HTTP response behaviour

**[implemented, locally tested through the real app]**

| Situation | Status | Body |
|---|---|---|
| No key | **201** (unchanged) | `JobResponse` — field set asserted identical to the schema |
| New key, valid request | **201** | `JobResponse` |
| Same key + payload, job `running` | **202** | existing `JobResponse` |
| Same key + payload: `succeeded` / `partial` / `failed` / `outcome_unknown` / `recovering` (storage or accounting pending) | **200** | existing `JobResponse`, returned exactly as stored (signed URL only for stored results) |
| Same key, different payload | **409** | `{"detail": "<plain message>", "code": "idempotency_key_reused"}` |
| Same key, another user in the same brand | **409** | same generic body — no job id, status, prompt, owner or URL |
| `Idempotency-Key` ≠ `X-Idempotency-Key` (or repeated lines disagree) | **400** | `{"detail": …, "code": "idempotency_key_mismatch"}` |
| Malformed, empty or oversized key (rule: 16–100 chars of `[A-Za-z0-9_-]`, never trimmed or truncated) | **400** | `{"detail": …, "code": "idempotency_key_invalid"}` |
| No model for the settings | **409** (unchanged) | `{"detail": …}` |

* **Ordering:** keys are validated **after** authentication, the `content.create` check and the
  studio gate, so an unauthorized caller learns nothing about keys.
* **`detail` stays a plain string** because the web client's `formatDetail` JSON-stringifies
  object-shaped details.

## 6. Tenant isolation

**[implemented, locally tested]**

* **Scope:** the key's scope is the server-resolved `TenantContext.organization_id` + `brand_id`,
  never taken from the request body. The same key in another organization or brand creates an
  **independent** job; nothing is replayed across scopes, so there is no existence oracle.
* **Other users:** a different user in the same brand with the same key and payload gets the
  generic 409. A **viewer** (no `content.create`) is refused with **403** before any idempotency
  processing.
* **Cross-tenant reads:** a cross-org GET of another tenant's job id returns 404 (existing
  behaviour). A foreign brand header is refused by the real tenant resolver with 403/404.
* **Existing RBAC, tenant resolution and recovery-endpoint authorization are unchanged.**
* **Logs:** a key is logged only as a 12-hex `key_digest`; raw keys and prompts are never logged.
  Conflict logs carry only the reason (`user` / `fingerprint`).

## 7. Test evidence (all **locally tested**; disposable PostgreSQL 17.11, since destroyed)

### 7.1 New suite — `tests/creative/test_gateway_idempotency_service.py`: **62 passed** (×3 runs)

| Layer | Count | Covers |
|---|---|---|
| Key handling (unit) | 16 | primary only; compat only; both identical; both different → mismatch; repeated header lines; missing → keyless; 9 invalid/oversized/padded/empty/unicode cases; 100 accepted, 101 rejected (no truncation) |
| Fingerprint (unit) | 17 | identical → equal; prompt, case, inner whitespace, aspect, resolution, mode, manual model and task → differ; compare set order/duplicates → equal; auto ignores `model_ids`; omitted ≡ default; NFC, CRLF and trim; explicit `v1:` + 64 hex, ≤ 128; matches the repo canonical-JSON convention; stored request has no prompt |
| Bounded retry (unit) | 1 | conflicting row vanishes → `_CLAIM_ATTEMPTS` inserts, then an error; provider never called |
| Service on real PG | 15 | new key → one job and one provider call; three repeats → no new job, no provider call, one audit row; different keys → two jobs; different payload → conflict; other user → conflict; **every state** (running, recovering, succeeded, partial, failed, outcome_unknown) replayed as-is and never re-executed, with a payload change refused; org/brand scoping; **concurrency** with 2 and 6 contenders; keyless unchanged |
| Real HTTP (full app, real resolver + RBAC) | 13 | keyless 201 with schema unchanged; 201 → 200 replays via each header and both; compat header alone; running → 202; four 400 cases; oversized key not truncated onto an existing job; 409 different payload; 409 other editor (no leakage); viewer 403; cross-org and cross-brand create independent jobs, cross-org GET 404, foreign brand header refused |

**How the concurrency test works:** a race widener makes every contender pass the read-first
lookup **before anyone inserts**. All of them therefore hit `INSERT … ON CONFLICT` together, and
only the index decides. Result: exactly one created, N−1 replayed, every contender received the
winner's job id, one provider call in total and one row.

### 7.2 Mutation checks on the final code — the tests catch broken guarantees

Each mutant was applied from an in-memory original, the suite was run, and the file was restored
in a `finally`. Both files were confirmed byte-identical afterwards.

| Mutant | Result |
|---|---|
| Plain `INSERT` (no `ON CONFLICT`) | **caught** (2 failed) |
| Fingerprint not compared | **caught** (8 failed) |
| User not compared | **caught** (2 failed) |
| Router ignores replay status | **caught** (2 failed) |
| Losers not handed the winner's job (earlier, pre-format run) | **caught** (2 failed) |

### 7.3 Database mutant

With `uq_creative_generation_job_idem` dropped, **15 keyed tests fail** with the `ON CONFLICT`
inference error, so keyed requests fail closed and are never silently duplicated. The 47 unit and
keyless tests still pass. The index was restored through 0093's own rerun path, back to 62/62.

### 7.4 Regression — exact commands (`apps/api`, `DATABASE_URL` / `TEST_DATABASE_URL` = disposable PG 17.11 at head 0093)

| Command | Result |
|---|---|
| `pytest tests/creative/test_gateway_idempotency_service.py` (×3) | 62 passed ×3 |
| `pytest tests/creative/test_gateway.py tests/creative/test_gateway_cs3.py` | 23 passed |
| `pytest tests/creative/test_gateway_cs41a.py` (CS-4.1a durable recovery) | 31 passed |
| `pytest tests/creative/test_gateway_idempotency_index_pg.py` (CS-4.1b.1) | 17 passed |
| `pytest tests` (full backend) | **3015 passed, 0 failed, 85 skipped** (= 2953 before + 62 new; skips are Redis-gated, the opt-in paid-provider smoke test and a Docker-only test) |
| `alembic check` | "No new upgrade operations detected." |
| `ruff check` (4 files) | clean except `router.py:3 I001`, which is **identical to the finding at HEAD** (pre-existing) |
| `ruff format --check` (`idempotency.py`, `service.py`, new test) | formatted; `service.py` hunks are all in CS-4.1b.2 regions |
| `pyright` (4 files) | **0 errors** |

### 7.5 PostgreSQL versions actually verified

* **17.11 — verified locally.**
* **16 — PENDING.** It is not installed locally, and CI hasn't run for this branch: CI triggers
  only on push/PR to `main`/`develop`, and its backend pytest selection does not include
  `tests/creative` (see the CS-4.1b.1 report §7.4).
* **Production version — NEEDS-VERIFY** (not pinned in `render.yaml`).

## 8. Security review

* No secrets were added. The only key-like string is the existing test placeholder
  `sk-test-not-a-real-key`.
* Conflict responses carry no job data. Replays return only what `GET /generations/{id}` already
  returns to the same authorized user.
* No raw prompt goes into the new columns or into `params["request"]`.
* Replays never load `params`, which can hold CS-4.1a's transient recovery capture.

## 9. Known limitations

1. **Keyless requests are still unprotected.** The key is optional (backward compatibility), so
   duplicates remain possible until the frontend sends keys (CS-4.1b.4) and the key is made
   required.
2. **A `running` replay returns 202 without `Location` / `Retry-After` headers**, and there is no
   `replayed` body field or `Idempotent-Replayed` header. Clients can poll the existing
   `GET /generations/{id}`. These were deferred so the response schema stays unchanged.
3. **Fingerprint v1 only.** A stored fingerprint with a different version would currently get a
   409. `params["request"]` is persisted so a later version can recompute before comparing.
4. **A key is bound only once a job row exists.** A request rejected before T0 (validation, RBAC,
   `SelectionError`) binds nothing, so retrying it re-evaluates — intended, as nothing was billed.
5. **Stranded jobs:** a job whose owner process died stays `running` (replays get 202) until
   CS-4.1a's sweep settles it, after at most ~15 minutes stale. It is never re-executed by a replay.
6. **Payload vs. user conflicts look identical.** Both use the same generic 409, by design.
7. **409, not IETF 422**, for a reused key, per the approved contract.
8. **Still synchronous** (CS-4.4). The gateway POST is still outside the `"gen"` rate-limit scope
   (CS-4.3).
9. **Not verified across multiple physical API processes** — only concurrent DB sessions in one
   process. The mechanism is database-side, so this is expected to hold, but it is unverified.

## 10. Explicitly deferred — CS-4.1b.3 and later

* **CS-4.1b.3 (API contract completion):**
  * `replayed` body field and `Idempotent-Replayed` header;
  * `Location` + `Retry-After` on 202;
  * the key-required policy (400 `idempotency_key_missing`) once clients send keys;
  * OpenAPI examples and API documentation;
  * a fingerprint version-recompute path.
* **CS-4.1b.4:** frontend key lifecycle (`crypto.randomUUID` per Generate click, reuse on
  retries, polling on 202, replay and 409 UX).
* **CS-4.1b.5–7:** PG 16 verification, adding `tests/creative` to CI, full web + backend
  regression.
* **Unchanged and separate:** CS-4.2 (provider-call ledger), CS-4.3 (rate limit and quota),
  CS-4.4 (background generation), CS-7 (job-table unification).
