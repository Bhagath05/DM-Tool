# FF-6 — Frontend Status Cleanup

| | |
|---|---|
| Branch | `feature/creative-studio-cs3-image-mvp` |
| Base commit | `da85230afd29483184a1e74a9eedee1a04ec8372` (CS-4.1b.5.1) |
| Scope | Follow-up FF-6 from CS-4.1b.5.1: centralize the last direct `"recovering"` comparison |
| Status | Implemented and tested locally. Committed locally only. **Not pushed, not merged, not deployed.** |

## 1. Problem identified

CS-4.1b.5.1 created `apps/web/src/lib/gateway-status.ts` as the single source of truth for Creative Studio gateway statuses. Its final review found one direct comparison of a gateway status string still in the component:

```ts
// gateway-image-studio.tsx — paused branch of startPolling
setNotice(lastStatus === "recovering" ? MSG.pausedRecovering : MSG.paused);
```

This duplicated the status vocabulary outside the central module, which F4 said to avoid. It had no functional defect.

**The search covered all frontend source, not just this component.** It looked for every `"recovering"` literal, and for every `===` / `!==` comparison against any gateway job status or result phase, across `apps/web/src`.

- **The line above was the only direct gateway status comparison.** The other `"recovering"` hits in non-test source are comments (`gateway-image-studio.tsx` ×2, `gateway-generation.ts` ×2).
- **The `current.status === "queued" || … === "running"` loops in `lib/api.ts`** (lines ~3702, 3777, 3866, 3948) **belong to a different state machine**: the P0-2A `GenerationJob` (`queued | running | completed | failed`) for campaigns, visuals, ads and content. They are not the creative gateway. They were deliberately **left untouched**, because folding them into `gateway-status.ts` would mix two unrelated status systems.

**Why no existing helper already covered it.** The nearest existing classification would be "not generating and not terminal", but that also matches **unknown** statuses. Using it would change behaviour: an unknown status that outlasts the window would show the recovery wording instead of the generic paused message. A dedicated helper is therefore needed, and it isn't redundant. Mutation MA in §5 shows the tests catch exactly this mistake.

## 2. Previous implementation

- `gateway-status.ts` already exported `presentJobStatus`, `isTerminalJobStatus` and `isGeneratingJobStatus`.
  - `isGeneratingJobStatus` is `status === "running"`, the convention for a single-status classification.
- The component used `isGeneratingJobStatus` for its running checks, but compared `"recovering"` inline in the paused branch.

## 3. Exact change

`apps/web/src/lib/gateway-status.ts` gets one helper, written the same way as `isGeneratingJobStatus`:

```ts
/** The image was generated and the backend is still recovering it (saving the image
 *  or recording its cost). Non-terminal, like `running`. Unknown statuses are neither. */
export function isRecoveringJobStatus(status: string): boolean {
  return status === "recovering";
}
```

`apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx` changes by one import and one line:

```diff
-          setNotice(lastStatus === "recovering" ? MSG.pausedRecovering : MSG.paused);
+          setNotice(isRecoveringJobStatus(lastStatus) ? MSG.pausedRecovering : MSG.paused);
```

**Not changed:**
- The status tables, labels, messages, tones and terminal flags.
- The `MSG` text, including `MSG.paused` and `MSG.pausedRecovering`.
- The `data-status` / `data-phase` diagnostic attributes.
- Polling (`pollUntilSettled`, the 3-minute window, Retry-After), and the recovery and terminal handling.

The component now contains no direct gateway status-string comparisons.

## 4. Files modified

1. `apps/web/src/lib/gateway-status.ts` — added `isRecoveringJobStatus`.
2. `apps/web/src/lib/gateway-status.test.ts` — 2 tests.
3. `apps/web/src/app/(app)/studio/_components/gateway-image-studio.tsx` — import plus one-line replacement.
4. `apps/web/src/app/(app)/studio/_components/gateway-image-studio.idempotency.test.tsx` — 1 table test (3 cases).
5. `docs/production/FF-6_FRONTEND_STATUS_CLEANUP.md` — this report (new).

No backend, migration, API contract, provider, CI, auth/RBAC/tenant, or other frontend file was changed.

## 5. Tests executed and results

**New tests.**
- `gateway-status.test.ts`:
  - `isRecoveringJobStatus` is true only for `recovering`. It was checked against every backend job status plus `__unknown__`, `RECOVERING`, `""` and `__proto__`.
  - `recovering` stays non-terminal and non-successful, with no success wording.
  - **Consistency:** every backend status is exactly one of generating, recovering or terminal; unknown statuses (`queued`, `pending`, `reticulating`, `constructor`) are none of these, so they keep the neutral fallback.
- `gateway-image-studio.idempotency.test.tsx`: for a last status of `running`, `recovering` and an unknown `reticulating`, a window expiry shows that status's own paused message. Each case also checks:
  - 90 checks, i.e. the unchanged 3-minute window at 2 s.
  - No recovery wording unless the status is recovering.
  - No success message and no image.
  - The badge is correct ("Recovering" or "Status unavailable"; no card while still generating).
  - "Check status" is offered.
  - Exactly one submit.

**Existing tests that still cover the rest of your test list, all passing.**
- Terminal statuses stay terminal: the `it.each` over succeeded, partial, failed and outcome_unknown, and the exact match against the backend terminal set.
- The unknown-status neutral fallback (7 values).
- Polling behaviour: Retry-After, window, transient errors, loss of access, cancel, one loop per job.
- Recovery handling: running → recovering → succeeded / failed, a new request answered `recovering`, timeout during recovery, manual resume, no resubmission.
- No false success: the F2 suite.

**Commands.** All were run in `apps/web`; the scripts are as named in `package.json`.

| Command | Result |
|---|---|
| `pnpm -s vitest run src/lib/gateway-status.test.ts src/lib/gateway-generation.test.ts src/lib/api.gateway.test.ts "src/app/(app)/studio/_components/"` | 6 files, **157 passed** |
| `pnpm test` (`vitest run`) | exit 0 — 84 files, **939 passed** (CS-4.1b.5.1 baseline 934; +5 new) |
| `pnpm typecheck` (`tsc --noEmit`) | exit 0 |
| `pnpm lint` (`eslint .`) | exit 0 — 0 errors, 21 pre-existing warnings, none in FF-6 files |
| `pnpm build` (`next build`) | exit 0 — compiled successfully (`/studio`, `/studio/image` built) |

**Per-file counts:**
- `gateway-status.test.ts`: 35 (was 33).
- `gateway-image-studio.idempotency.test.tsx`: 41 (was 38).
- `gateway-generation.test.ts`: 43, unchanged.
- `api.gateway.test.ts`: 29, unchanged.
- `gateway-image-studio.test.tsx`: 5, unchanged.

**Mutation checks.** The two source files were restored afterwards; final sha256 identical.

| Mutation | Result |
|---|---|
| MA — helper = "not generating and not terminal" (misclassifies unknown statuses) | 3 tests fail |
| MB — helper always `false` | 4 tests fail |
| MC — helper always `true` | 4 tests fail |
| MD — component ignores the helper (always the generic paused message) | 2 tests fail |

**Not run, by instruction:** pyright, and the backend suites. No backend file changed.

## 6. Behaviour unchanged

- **Same results for every status.** For any `lastStatus`, `isRecoveringJobStatus(lastStatus)` returns exactly what `lastStatus === "recovering"` returned, so the branch selects the same message for every input.
- **Nothing else touched.** No other code path, message, attribute, polling parameter, or terminal / successful classification changed.
- **Unchanged tests still pass.** All 934 tests that existed before FF-6 pass, with none of their assertions edited.

## 7. Remaining limitations

- **Two single-status helpers.** `isGeneratingJobStatus` and `isRecoveringJobStatus` each compare against a string literal inside `gateway-status.ts`, rather than reading a flag from the `JOB_STATUSES` table. This follows the existing convention and keeps the literals in the one central module. The consistency test guards against the classifications contradicting each other or the table.
- **Paused wording still lives in the component.** It is in `MSG.paused` / `MSG.pausedRecovering`, because it's request-level, time-window text rather than a status presentation. Moving it would change more than FF-6 asked for.
- **`lib/api.ts` loops left out by design.** The P0-2A `GenerationJob` loops are a separate state machine and still compare their own status values inline. Centralizing them would be a separate decision.
