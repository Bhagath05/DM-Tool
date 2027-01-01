# CS-4.1b.3 — Gateway API Contract and Replay Improvements

| Field | Value |
|---|---|
| Milestone | CS-4.1b.3 — API contract completion (local; **not committed, not pushed, not deployed**) |
| Branch / HEAD | `feature/creative-studio-cs3-image-mvp` @ `289a02aa9bf008a723dd9f6334b0ab992665c6ae` (unchanged) |
| Builds on | CS-4.1b.1 `ce0c060` (schema, unchanged) · CS-4.1b.2 `289a02a` (service, unchanged) · CS-4.1a recovery (unchanged) |
| Paid provider calls | **None** |
| PostgreSQL verified | **17.11 only** (local, disposable). PG 16 **pending**. CI **not run** |

Labels: **[implemented]** · **[locally tested]** (this machine) · **[recommendation]** (not
implemented) · **[unverified]**. Nothing in this milestone is externally verified.

---

## 1. Summary

**[implemented, locally tested]**

* **Replay indicator.** `POST /creative/gateway/generations` now returns
  `GenerationSubmitResponse`, which is `JobResponse` plus `replayed: bool`. It is set from the
  service's actual outcome: did **this request** create the job, or retrieve an existing one? It
  is never derived from job state.
* **Polling headers.** A running-job replay (**202**) carries `Location` (the tenant-scoped
  polling URL) and `Retry-After: 2`. Settled replays (**200**), created jobs (**201**) and
  errors carry neither.
* **OpenAPI.** The specification documents every status: the 200/201/202 model, the 202
  headers, and the 400 error model.
* **Adoption logging.** Requests without a key emit `gateway.idempotency.keyless_request`, to
  measure adoption before any mandatory-key change.

All CS-4.1b.2 guarantees are unchanged: one job per key, the unique index as arbiter, read-only
replays with no provider call, generic 409s, keyless compatibility. Nothing in the service,
migration, model or recovery code changed.

## 2. Files changed

| File | Change |
|---|---|
| `apps/api/aicmo/modules/creative/gateway/schemas.py` | `GenerationSubmitResponse(JobResponse)` adds `replayed: bool` (required, so it can never default silently). `GatewayErrorResponse {detail, code}` (documentation model). |
| `apps/api/aicmo/modules/creative/gateway/router.py` | POST `response_model` → `GenerationSubmitResponse`; 202-only `Location` + `Retry-After`; `_poll_path`; `POLL_RETRY_AFTER_S = 2`; keyless log event; OpenAPI `responses`. |
| `apps/api/tests/creative/test_gateway_api_contract.py` | **New** — 15 tests (§10). |
| `apps/api/tests/creative/test_gateway_idempotency_service.py` | **One assertion updated**, disclosed in §9. |
| `docs/production/CS-4.1b.3_GATEWAY_API_CONTRACT.md` | This report. |

Not changed: `service.py`, `idempotency.py`, `models.py`, migration 0093, CS-4.1a recovery,
frontend, configuration and dependencies.

## 3. Final HTTP contract — `POST /api/v1/creative/gateway/generations`

**[implemented, locally tested]** Checks run in this order: authentication → tenant, brand and
membership resolution → `content.create` → studio gate → key validation → create-or-replay.

| Scenario | Status | Body | Headers |
|---|---:|---|---|
| No key (legacy client) | **201** | `GenerationSubmitResponse`, `replayed=false` | — |
| New keyed request | **201** | `GenerationSubmitResponse`, `replayed=false` | — |
| Replay, job running | **202** | existing job, `replayed=true` | `Location`, `Retry-After: 2` |
| Replay, succeeded / partial | **200** | existing job, `replayed=true` | — |
| Replay, failed | **200** | existing job, `replayed=true` | — |
| Replay, outcome unknown | **200** | existing job, `replayed=true` | — |
| Replay, storage/accounting pending (`recovering`) | **200** | existing job, `replayed=true` | — |
| Same key, different request | **409** | `{"detail": str, "code": "idempotency_key_reused"}` | — |
| Same key, different user in the brand | **409** | identical generic body | — |
| Conflicting key headers | **400** | `{"detail": str, "code": "idempotency_key_mismatch"}` | — |
| Malformed / oversized key | **400** | `{"detail": str, "code": "idempotency_key_invalid"}` | — |
| No verified model for the settings | **409** | `{"detail": str}` (pre-existing shape) | — |
| Missing `content.create` | **403** | `{"detail": str}` (pre-existing shape) | — |
| Not authenticated | **401** | pre-existing | — |
| Result recorded nowhere (database down) | **503** | `{"detail": str}` (pre-existing) | — |

* `GET /generations/{id}` and `GET /generations` keep **`JobResponse` exactly** (verified:
  no `replayed` field).
* A replayed body is the stored job exactly as `GET` would return it to the same authorized
  user.

## 4. Replay identification

**[implemented]**

* **Field, not header.** The frontend's `request()` helper returns only the JSON body
  (`apps/web/src/lib/api.ts`), so a header would be invisible to the only real client. The field
  is **additive**:
  * the web `GatewayJob` TypeScript interface is hand-written, with no OpenAPI codegen;
  * its JSON consumers ignore unknown fields;
  * `pnpm typecheck` and the studio tests pass unmodified (§10).
* **POST only.** "Replayed" describes a *submission*, not a job. `GET` and history therefore
  keep `JobResponse`; adding a misleading `replayed=false` to reads was avoided.
* **Truthful for keyless requests.** `replayed=false`, because the request did create the job.
* **No `Idempotent-Replayed` header** was added. It would duplicate the field, and nothing
  consumes it (**[recommendation]**: add one only if a non-browser client needs it).

## 5. Polling headers and behaviour

**[implemented, locally tested]**

* `Location` comes from the app's own routing:
  `request.scope["root_path"] + app.url_path_for("read_generation", job_id=…)`. Today that is
  `/api/v1/creative/gateway/generations/{id}`, the existing tenant-scoped `content.read` GET.
  It is **relative** on purpose: no proxy-header configuration exists, so an absolute URL could
  carry the wrong scheme or host behind the hosting proxy, and RFC 9110 permits a relative
  `Location`.
  * The mount prefix and a non-empty `root_path` are both covered by a unit test.
  * The route name is unique in the app (verified).
* **`Retry-After: 2` (seconds).** Generations take about 15–18 s (CS-3.1.3), so this means
  roughly 8 polls per generation. It is an integer, the same form the rate limiter uses
  (`Retry-After: 60`).
* **No `Location` on 201**, a deliberate choice:
  * no other endpoint in the repo sets `Location` on 201;
  * the synchronous 201 body already holds the job id and its final state;
  * leaving it out keeps keyless response headers unchanged.
* **Settled replays (200) advertise nothing.**
* The backend has no sleeps or polling loops.
* **[recommendation for clients]** Poll `Location` until the status is not `running`, and cap
  the total wait (see §11, limitation 1).

## 6. Keyless request policy — decision: **keep keys optional in this milestone**

**[decision + recommendation]**

| Factor | Finding |
|---|---|
| Frontend callers | The **only** caller (`gateway-image-studio.tsx` → `api.creativeGateway.generate`, `api.ts:5344`) sends **no key**. Enforcing now would turn every Generate click into a 400. |
| Other API consumers | None found in the repository (scripts, other apps, workers). The endpoint isn't a published public API. |
| Tests / integrations | Existing service-level tests call `run_generation` directly. HTTP tests cover the keyless path. |
| Retry behaviour | `request()` has no automatic retry. Today's duplicate risk is user-driven (double click, second tab, refresh) — exactly what CS-4.1b.4 keys address. |
| Duplicate paid-generation risk | Real but bounded: CS-4.1a prevents re-sends *within* a job; cross-request duplicates stay possible until clients send keys. |
| Backward compatibility | Vercel (web) and Render (API) deploy independently. A mandatory key must ship only after the keyed frontend is live. |
| Transition mechanism | **No existing configuration flag** for this. Adding one is a configuration change outside this milestone's authority. |

**Recommended transition** (each step needs approval):

1. **CS-4.1b.4:** the frontend sends a key per Generate click.
2. **Deploy and observe:** deploy the frontend, then watch `gateway.idempotency.keyless_request`
   (added now) drop to zero.
3. **Add a setting:** add an approved setting (for example `GATEWAY_REQUIRE_IDEMPOTENCY_KEY`,
   default off) that rejects keyless requests with `400 {"code": "idempotency_key_missing"}`.
4. **Flip it** in staging, then production.

## 7. Error handling

* `detail` is **always a plain, user-safe string**. The web client's `formatDetail`
  JSON-stringifies object-shaped details, so this matters.
* Idempotency errors add a machine-readable `code`. All other errors keep their pre-existing
  `{detail}` shape. Clients can tell the two 409s apart by the presence of `code`
  (`idempotency_key_reused`). No new status codes were introduced.
* Error responses never carry `Location` or `Retry-After`, and never include another job's id,
  status, prompt, fingerprint or URL (verified).

## 8. Authorization and tenant isolation

**[implemented, locally tested through the real resolver and RBAC]**

* **Order of checks:** key handling runs only after authentication, tenant, brand and membership
  resolution, `content.create` and the studio gate. A viewer gets **403** with no job
  information, even when presenting another user's key.
* **The polling URL is just the existing tenant-scoped GET:**
  * another organization gets **404** (indistinguishable from "no such job");
  * a foreign brand header is refused (**403/404**);
  * an unauthenticated caller gets **401**.

  None of these responses contains a URL or status.
* **Same brand, different user:** a generic **409**, never a replay.
* **Signed media URLs** are produced only inside responses to authorized callers, exactly as
  `GET` does.
* **Never returned:** the request fingerprint, `params["request"]` and the CS-4.1a recovery
  capture.
* **Header values** are validated against a strict allow-list before any database access.

## 9. Backward compatibility

* **Keyless status codes and headers:** unchanged (201, no new headers; verified).
* **Keyless body:** every pre-existing field is unchanged, plus `replayed: false`. This
  additive change is deliberate.
* **Disclosure — one CS-4.1b.2 assertion updated.**
  * The test is `test_http_keyless_request_is_unchanged`.
  * Its old assertion pinned the body to exactly `JobResponse`'s fields. It now pins
    `JobResponse` fields + `replayed`, asserts `replayed is False`, and asserts no polling
    headers.
  * This tightens the contract rather than loosening it.
* **`GET` / history schemas:** unchanged (verified).
* **Frontend:** `pnpm typecheck` and the gateway-studio + api-client tests pass **without any
  frontend change**.

## 10. Test evidence — all **locally tested** on disposable PostgreSQL 17.11 (since destroyed)

### 10.1 New suite — `tests/creative/test_gateway_api_contract.py`: **15 passed** (×3)

| Area | Tests |
|---|---|
| Replay indicator | new keyed job → `false`, no polling headers; replays of running (202), succeeded, partial, failed, outcome_unknown, recovering (200) → `true` with the exact field set, the right status and headers, and 0 provider calls; same succeeded job is `false` to its creator and `true` to the replay |
| Polling | `Location` resolves via GET to the same job (and GET has no `replayed`); polling URL refused cross-org (404), foreign brand (403/404), anonymous (401) with no leakage; `_poll_path` honours the mount prefix and `root_path` |
| Contract | error shapes (400/400/409 → `{detail, code}`; SelectionError 409 and RBAC 403 → `{detail}`), none with polling headers or job disclosure; GET and history keep `JobResponse`; OpenAPI documents 200/201/202 → `GenerationSubmitResponse`, 202 headers, 400 model, GET → `JobResponse` |
| Concurrency regression | 5 concurrent HTTP POSTs forced through `ON CONFLICT` together → exactly one `201 replayed=false`, four replays of the same job id (202s carry the correct `Location` / `Retry-After`), **one provider call**, one row |

### 10.2 Mutation checks — the new tests catch contract breakage

Each mutant was applied from an in-memory original and restored in a `finally`. `router.py` was
confirmed byte-identical afterwards.

| Mutant | Result |
|---|---|
| `replayed` derived from job state | **caught** (5 failed) |
| `replayed` always False | **caught** (8 failed) |
| 202 without `Location` | **caught** (4 failed) |
| 200 replays advertise polling | **caught** (5 failed) |

### 10.3 Exact commands and results (`apps/api`, `DATABASE_URL`/`TEST_DATABASE_URL` → disposable PG 17.11 at head 0093)

| Command | Result |
|---|---|
| `pytest tests/creative/test_gateway_api_contract.py` (×3) | 15 passed ×3 |
| `pytest tests/creative/test_gateway_idempotency_service.py` | 62 passed |
| `pytest tests/creative/test_gateway.py tests/creative/test_gateway_cs3.py` | 23 passed |
| `pytest tests/creative/test_gateway_cs41a.py` | 31 passed |
| `pytest tests/creative/test_gateway_idempotency_index_pg.py` | 17 passed |
| `pytest tests` (full backend, final files) | **3030 passed, 0 failed, 85 skipped** (= 3015 + 15 new) |
| `alembic check` | "No new upgrade operations detected." |
| `ruff check` (4 files) | clean except `router.py:3 I001`, **identical to HEAD** (pre-existing) |
| `ruff format --check` (4 files) | formatted |
| `pyright` (4 files) | **0 errors** |
| `apps/web: pnpm typecheck` | exit 0 |
| `apps/web: pnpm vitest run …/gateway-image-studio.test.tsx src/lib/api.test.ts` | 2 files, 14 tests passed |

**PostgreSQL 16: pending (not run). CI: not run** — it triggers only on `main`/`develop`, and its
pytest selection excludes `tests/creative`. **Production Postgres version: NEEDS-VERIFY.**

## 11. Known limitations

1. **A stranded `running` job keeps returning 202.** If the owner process died, the job stays
   `running` until CS-4.1a's sweep settles it, after at most ~15 min stale. Clients must cap
   their polling. **[recommendation]** Show "still working — check history" after about 2–3 min.
2. **Keys stay optional**, so cross-request duplicates are possible from keyless clients
   (§6 transition).
3. **`Retry-After` is fixed** at 2 s, not adaptive to queue or provider latency.
4. **The relative `Location` assumes the API is served at its origin root.** A future proxy
   sub-path is handled only if it is exposed to ASGI as `root_path` **[unverified in a deployed
   environment]**.
5. **The two 409s are distinguished only by the presence of `code`.** The SelectionError 409 has
   no code. This is pre-existing and kept for compatibility.
6. **Not verified on PG 16, in CI, or across multiple physical API processes.**

## 12. Deferred to CS-4.1b.4 (frontend)

* Generate one key per Generate click (`crypto.randomUUID()`), held in a `useRef` in-flight
  guard. Snapshot the payload at click time and reuse the same key and body on transport
  retries.
* On **202**, poll the `Location` URL after `Retry-After`, with a capped total wait.
* Show a plain-language notice when `replayed` is true ("This is the image you already asked
  for — you weren't charged twice").
* Handle `409` + `code: "idempotency_key_reused"`: never auto-resubmit with a new key; ask the
  user to press Generate again.
* Add `replayed?: boolean` to the `GatewayJob` TypeScript type (optional, so the history and GET
  shapes stay valid).
* Then the §6 transition: observe `keyless_request`, and add the approved enforcement setting.
