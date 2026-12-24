# CS-4.1b.4 — Frontend Idempotency Integration

| Field | Value |
|---|---|
| Milestone | CS-4.1b.4 — Creative Studio frontend integration (local; **not committed, not pushed, not deployed**) |
| Branch / HEAD | `feature/creative-studio-cs3-image-mvp` @ `73d072470a276665a307d747e99b6b8e8f06555e` (unchanged) |
| Backend contract used | CS-4.1b.2 (`289a02a`) + CS-4.1b.3 (`73d0724`) — **unchanged** |
| Paid provider calls | **None** (all frontend tests mock the API; the backend tests mock the provider) |
| PostgreSQL / CI | Backend regression re-run on local PG **17.11** only. PG 16 **pending**. CI **not run** |

Labels: **[implemented]** · **[locally tested]** · **[unverified]** · **[recommendation]**.

---

## 1. Summary

**[implemented, locally tested]** `/studio/image` now drives the gateway's idempotency contract:

* **One key per Generate action.** It is bound to a frozen snapshot of the exact request. Every
  retry re-sends that key and that payload, never a fresh identity.
* **Bounded retries, ambiguous failures only.** Only network errors, client timeouts and 5xx
  are retried, with the same key. Definitive answers (4xx) are never retried.
* **Unconfirmed outcomes are never guessed.** When retries are exhausted, the user sees "we
  couldn't confirm" and can **Check again**, which re-sends the same key.
* **Replays use the server's own flag.** `replayed` comes from the server (CS-4.1b.3) and is
  never inferred from job state.
* **202 handling.** The client polls the validated `Location` after `Retry-After`, within a
  bounded window, with one loop per job. Checks then pause, with a **Check status** resume that
  is GET-only and never resubmits.
* **No keyless path remains.** The keyless `creativeGateway.generate()` was removed; the only
  submit method requires a key.

The backend's PostgreSQL unique index remains the source of truth. Nothing in the client
replaces it.

## 2. Files changed

| File | Change |
|---|---|
| `apps/web/src/lib/api.ts` | **(a)** `request()` → thin wrapper over a new `requestWithResponse()` that also returns `status` + `headers`. Every existing caller gets the identical result, and the existing `api.test.ts` passes unchanged. **(b)** `creativeGateway.submit(payload, {idempotencyKey, signal})` replaces the keyless `generate()`: it sends only `Idempotency-Key`, refuses malformed keys without a request, and returns `{job, httpStatus, location, retryAfter}`. **(c)** `creativeGateway.pollJob(location, jobId)`. **(d)** `resolveGatewayPollPath` (strict validation). **(e)** Types `GatewaySubmitJob` (`replayed`), `GatewaySubmission`, `GatewayPollTarget`. |
| `apps/web/src/lib/gateway-generation.ts` | **New.** Pure, dependency-injected policy: key minting, request signature, `attemptFor`, `isAmbiguousFailure`, `submitAttempt` (bounded same-key retries), `parseRetryAfter`, `pollUntilSettled` (bounded, read-only), `sleep`. |
| `apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx` | Phase state machine, synchronous in-flight guard, attempt binding, replay notices, the single polling loop, **Check again** / **Check status**, and unmount cleanup. The visual design is unchanged; only a neutral status line and two inline text actions were added. |
| `apps/web/src/app/(app)/studio/_components/gateway-image-studio.test.tsx` | **Modified — mock plumbing only** (disclosed): `generate` → `submit` returning the new envelope. All assertions are unchanged. |
| `apps/web/src/app/(app)/studio/_components/gateway-image-studio.idempotency.test.tsx` | **New** — 19 component tests (§9.1). |
| `apps/web/src/lib/gateway-generation.test.ts` | **New** — 35 unit tests for `gateway-generation.ts` (§9.1). |
| `apps/web/src/lib/api.gateway.test.ts` | **New** — 29 API-client tests at the fetch boundary (§9.1). |
| `docs/production/CS-4.1b.4_FRONTEND_IDEMPOTENCY_INTEGRATION.md` | **New** — this report. |

**Eight files in total:** three modified (`api.ts`, `gateway-image-studio.tsx`,
`gateway-image-studio.test.tsx`) and five new (`gateway-generation.ts`,
`gateway-generation.test.ts`, `api.gateway.test.ts`, `gateway-image-studio.idempotency.test.tsx`,
and this report).

Not changed: anything under `apps/api` (service, idempotency module, router, schemas, models,
migration 0093, CS-4.1a recovery), configuration, dependencies, and the lockfile.

## 3. Request-key lifecycle and payload binding

**[implemented, locally tested]**

| Case | Behaviour |
|---|---|
| New generation | `newIdempotencyKey()` → `crypto.randomUUID()`, else `crypto.getRandomValues` (128 bits). There is **no** `Math.random`, time, prompt or user-id fallback; without secure randomness generation refuses to start. |
| Payload binding | `attemptFor` freezes a copy of the request (including `model_ids`) at click time. Retries send that frozen payload, never the current form. |
| Transport retry | Same key, same payload object (§4). |
| New user generation | Any click after the previous attempt **settled** gets a brand-new key, even for an identical prompt. |
| Same request again while the previous one is **unresolved** (unconfirmed or still running) | Treated as a **retry of that request**: same key. This is the safe reading of "the request may have reached the backend". The server then replays or creates exactly once. |
| Different request while one is unresolved | New key. The unresolved key is never sent with a different payload. |
| Double click | A synchronous `useRef` guard means a second click in the same frame sends nothing (async React state alone cannot prevent this). |

Requests are compared by `requestSignature`: canonical JSON of mode, task, prompt, model_ids,
aspect_ratio and resolution. It is computed only in memory, never sent or stored.

## 4. Retry behaviour

**[implemented, locally tested]**

* **Ambiguous failures** (the request may have reached the server): network or connection
  errors, client timeout (`AbortError`), HTTP 5xx and 408. These are retried **with the same key
  and payload**:
  * at most **3 tries** in total (`SUBMIT_MAX_ATTEMPTS`);
  * delays of 1 s, then 3 s;
  * no request storms, and nothing unbounded.
* **Definitive answers** (400, 401, 403, 404, 409, 422, 429) are **never** retried
  automatically. Existing messages are kept; the reused-key 409 gets a plain "please press
  Generate again", and the next press mints a new key.
* **Retries exhausted:** the attempt is kept as *unresolved* and the UI says it couldn't
  confirm. **Check again** re-sends the same attempt.
* **Client timeout: 150 s per try**, above the server executor's worst case (~140 s); typical
  generations take about 15–20 s. It is long on purpose (§11, limitation 3).

## 5. Replay handling

**[implemented, locally tested]**

* **201, `replayed=false`:** the result is shown exactly as before, and **no polling** happens.
* **200, `replayed=true`:** the *existing* job is shown with "This image was already requested,
  so we're showing the existing result — you weren't charged twice." No provider call, no
  polling and no duplicate UI entry (the result card is replaced, not appended).
* **202, `replayed=true`:** monitoring resumes (§6).
* History is re-fetched from the server after a job settles, so the same job is never listed
  twice.

## 6. HTTP 202 polling

**[implemented, locally tested]**

* **Location validation.** `resolveGatewayPollPath(location, jobId)` resolves `Location` against
  the configured `NEXT_PUBLIC_API_URL` origin and accepts it **only** if it is exactly
  `/api/v1/creative/gateway/generations/{jobId}`. It rejects:
  * other origins and protocol-relative `//host` URLs;
  * other ports, paths and job ids;
  * query strings, fragments, embedded credentials, `javascript:` and junk.

  A rejected Location is **never requested**. The canonical path for the job id the server
  returned is used instead, and an invalid job id makes no request at all.
* **The poll request** goes through the existing `request()` client: cookie auth, CSRF and
  tenant headers, so the GET stays tenant-scoped exactly as before.
* **Pacing:** `Retry-After` is honoured (integer seconds, clamped to 1–30; default 2 s; the
  HTTP-date form falls back to 2 s).
* **Settling and loss:** any non-`running` status (succeeded, partial, failed, outcome_unknown,
  recovering) ends polling. 401/403/404 end it with "we can't check on this image any more".
  Transient failures are tolerated inside the window.
* **One loop per job:** a second start for the same job is a no-op, and starting a loop always
  aborts any previous loop.
* **Unmount** aborts polling and pending retries.

## 7. Timeout and resume

**[implemented, locally tested]**

* **Bounded window:** each round of status checks lasts at most **3 minutes** (`POLL_WINDOW_MS`;
  ~90 checks at 2 s).
* **When the window elapses:** "Status checks paused. Your image may still be generating — it
  will appear in your history when it's ready." This is **not** a failure. A stranded job can
  take up to ~15 min to settle server-side (CS-4.1a sweep).
* **Check status** restarts checks on the **same job** (GET only). Polling timeout **never**
  submits another generation; this is tested, and a mutant that resubmits is caught.

## 8. Refresh, navigation and security

**[implemented, with documented limitations]**

* **Leaving the page** stops retries and checks and submits nothing. An in-flight POST is not
  aborted: it finishes server-side, and the job appears in history.
* **Refresh mid-generation** loses the in-memory key **deliberately**:
  * No key or payload is persisted, so there are no raw keys or prompt text in
    `localStorage`/`sessionStorage`.
  * Auto-resuming "the running job in history" was **not** implemented. History is brand-wide
    and `JobResponse` has no owner field, so it could attach one user to another member's
    generation.
  * After a refresh the job is visible in history (existing behaviour). A new Generate click
    then mints a **new** key (§11, limitation 1).
* **History items** are display-only today. There is no "open from history" flow to integrate.

**Security:**

* **Keys never leave the request header.** They are not in the UI, logs, Sentry, URLs or
  storage. The existing Sentry capture records only `method` + `path`, and the path carries no
  key.
* **Keys are unpredictable.** They are validated against the server's rule before sending, and
  never re-sent with a different payload.
* **Polling URLs are allow-listed** to one exact route on one origin.
* **Backend authorization is untouched.** Polling uses the same tenant-scoped, cookie-authed
  client.
* **No new dependencies** were added.

## 9. Test evidence (all **locally tested**; frontend with mocked API, backend on disposable PG 17.11, since destroyed)

### 9.1 New frontend tests — 83 passed

| File | Tests | Covers |
|---|---|---|
| `src/lib/gateway-generation.test.ts` | 35 | Unique keys matching the server rule; `randomUUID` used; `getRandomValues` fallback with no `Math.random`; refusal without secure randomness; fresh key per new action; identical prompts in separate actions → different keys; unresolved identical request → same key; changed request → new key; frozen payload; signature; ambiguous vs. definitive classification; same-key retry; timeout keeps the key; bounded (3) attempts → unconfirmed; 4xx never retried; lifecycle end stops retries; `Retry-After` parsing and clamping; polling respects the interval, settles on every non-running status, pauses at the window, tolerates transients, stops on 401/403/404 and on cancel |
| `src/lib/api.gateway.test.ts` | 29 | Exactly one `Idempotency-Key` header (no `X-` variant); payload unchanged; tenant headers + credentials intact; key never in the URL; 201/200/202 envelope with `replayed`, `Location`, `Retry-After`; error `code` reachable; malformed keys never sent; abort signal passed; Location allow-list (3 accepted, 10 rejected forms); polling never contacts the untrusted host; invalid job id → no request |
| `…/gateway-image-studio.idempotency.test.tsx` | 19 | Fresh UUID key + unchanged payload; same-frame double click → one request; new action → new key; key never rendered; dropped connection retried with the same key and payload; bounded → "couldn't confirm" → **Check again** reuses the key; same request while unconfirmed reuses the key; changed request → new key; 403/400/409 not retried; reused-key 409 → no auto-resubmit, next try gets a new key; 200 replay note and a single result; 201 shows no note and doesn't poll; 202 polls `Location` after `Retry-After` (2 s, 2 s) and stops when settled; long job pauses (exactly 90 checks), no failure shown, **Check status** resumes without resubmitting; double resume → one loop; 404 stops without resubmitting; unmount stops checks and submits nothing |

### 9.2 Mutation checks — the tests catch broken guarantees

Each mutant was applied from the original file and restored in a `finally`. All three files were
confirmed byte-identical afterwards. **12 of 13 caught:**

| Mutant | Result |
|---|---|
| No in-flight guard | caught |
| Unresolved identical request gets a new key | caught |
| Unresolved key reused for a different request | caught |
| Retry mints a new key | caught (6 failed) |
| 202 not polled | caught |
| Polling timeout resubmits | caught |
| Polling survives unmount | caught |
| Unbounded retries | caught |
| 4xx retried | caught (11) |
| `Retry-After` ignored | caught |
| Untrusted `Location` followed | caught (10) |
| Wrong header sent | caught |
| **Same-job polling guard removed** | **not caught — equivalent mutant** |

The same-job guard is redundant with "starting a loop aborts the previous one", so at most one
loop runs either way. Removing **both** protections **is** caught by the duplicate-loop test.

### 9.3 Exact commands and results (`apps/web` unless noted)

| Command | Result |
|---|---|
| `pnpm vitest run src/lib/gateway-generation.test.ts src/lib/api.gateway.test.ts "src/app/(app)/studio/_components/gateway-image-studio.idempotency.test.tsx"` | 3 files, **83 passed** |
| `pnpm vitest run "src/app/(app)/studio" src/lib/api.test.ts` (existing studio + API-client suites) | 4 files, **37 passed** |
| `pnpm test` (full frontend suite) | **83 files, 874 passed**, 0 failed |
| `pnpm typecheck` | exit 0 |
| `pnpm lint` | exit 0 — 0 errors, 21 warnings, **none in files touched here** (ESLint on the 7 touched files: clean) |
| `pnpm build` (production) | exit 0; `/studio/image` built (5.98 kB) |
| `apps/api`: `pytest tests/creative/test_gateway_api_contract.py tests/creative/test_gateway_idempotency_service.py` | **77 passed** (the contract the client consumes) |
| `apps/api`: `pytest tests/creative/test_gateway.py …_cs3.py …_cs41a.py …_idempotency_index_pg.py` | **71 passed** |
| `git diff --check` | clean |

**Not performed:**

* **A live in-browser Generate.** It would call the real, paid OpenAI provider (a key is
  configured). The real client logic runs in the component tests instead.
* **PostgreSQL 16 and CI.**

## 10. Assumptions — [unverified]

* Browsers in use expose `crypto.randomUUID` or `crypto.getRandomValues`. Every modern browser
  does in a secure context.
* `NEXT_PUBLIC_API_URL` is the origin that serves `/api/v1/...` and issues the relative
  `Location`, as in every current deployment configuration.

## 11. Known limitations

1. **Refresh or navigation forgets the unresolved key** (no persistence, by design). Generating
   again after a refresh can create a second job if the first is still running. The earlier job
   remains visible in history.
2. **A polling round pauses after 3 minutes.** A stranded job may stay `running` for up to
   ~15 min server-side, so the user must press **Check status**.
3. **The rate limiter is a `BaseHTTPMiddleware` [unverified].** Starlette may cancel the server
   handler when a client disconnects. If a 150 s client timeout ever fires while a generation is
   still running server-side, that job could end as `outcome_unknown` (possibly billed) instead
   of completing. It would never be duplicated: the retry replays it.
4. **Two tabs mean two Generate actions**, so two keys and two jobs. The server cannot tell
   intent apart.
5. **"Same request while unresolved = retry"** is a deliberate interpretation. Users must change
   the request, or wait for it to settle, to force a genuinely new identical image.
6. **History is not refreshed while a job is being polled** (only after it settles).
7. **Keys are still optional server-side**, so other (non-browser) clients could omit them.

## 12. Deferred to CS-4.1b.5

* PG 16 verification, and adding `tests/creative` (backend) to the CI pytest selection.
* The mandatory-key transition from CS-4.1b.3 §6: deploy this frontend, watch
  `gateway.idempotency.keyless_request` reach zero, then add the approved enforcement setting.
* **[recommendation]** Refresh-safe resumption without client-side key storage. Either:
  * an owner-scoped "my in-progress generation" read; or
  * an owner field on `JobResponse`,

  so the studio can safely resume only the current user's running job after a refresh.
* Optional: refresh the history list while polling; adaptive `Retry-After`.
