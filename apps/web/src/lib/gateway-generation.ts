/**
 * CS-4.1b.4 — client side of gateway request idempotency.
 *
 * One logical Generate action = one idempotency key, bound to the exact payload it
 * was minted for. Every retry re-sends that same key and payload, so whatever the
 * network did, the server (whose PostgreSQL unique index is the real arbiter) can
 * only ever create one job and run one paid generation for it. Nothing here
 * replaces that guarantee; it only stops the client from minting a fresh identity
 * for a request that may already have reached the server.
 *
 * Pure and dependency-injected (sleep / clock / API functions) so every rule is
 * unit-testable. Keys are never logged, rendered, persisted or put in a URL.
 */

import { ApiError } from "./api";
import type { GatewayGenerateRequest, GatewayJob, GatewaySubmission } from "./api";
import { isTerminalJobStatus } from "./gateway-status";

// --- Submission policy --------------------------------------------------------
/** Above the server executor's worst case (~140 s); a generation normally takes
 *  ~15-20 s. Aborting a live request early risks the server abandoning it. */
export const SUBMIT_TIMEOUT_MS = 150_000;
/** Total tries for one logical request (1 + 2 retries), all with the same key. */
export const SUBMIT_MAX_ATTEMPTS = 3;
export const SUBMIT_RETRY_DELAYS_MS: readonly number[] = [1_000, 3_000];

// --- Polling policy (HTTP 202 replay of a still-running job) -------------------
export const POLL_DEFAULT_INTERVAL_S = 2;
export const POLL_MIN_INTERVAL_S = 1;
export const POLL_MAX_INTERVAL_S = 30;
/** Bounded window per round of status checks; afterwards checks pause (the job
 *  may still be running — a stranded one settles server-side within ~15 min). */
export const POLL_WINDOW_MS = 3 * 60_000;

export interface GenerationAttempt {
  readonly key: string;
  readonly payload: GatewayGenerateRequest;
  /** Canonical form of `payload`; equal signatures ⇔ the same logical request. */
  readonly signature: string;
}

export class SubmissionUnconfirmedError extends Error {
  constructor(readonly lastFailure: unknown) {
    super("The generation request could not be confirmed.");
    this.name = "SubmissionUnconfirmedError";
  }
}

export class GenerationCancelledError extends Error {
  constructor() {
    super("Cancelled.");
    this.name = "GenerationCancelledError";
  }
}

/** A cryptographically strong, unpredictable key. Never derived from prompts,
 *  users or time; there is deliberately no Math.random fallback. */
export function newIdempotencyKey(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  if (c && typeof c.getRandomValues === "function") {
    const bytes = c.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  throw new Error("Secure random numbers are unavailable in this browser.");
}

/** Stable, key-order-independent form of the fields that define a request. */
export function requestSignature(payload: GatewayGenerateRequest): string {
  return JSON.stringify([
    payload.mode,
    payload.task ?? null,
    payload.prompt,
    payload.model_ids ?? null,
    payload.aspect_ratio ?? null,
    payload.resolution ?? null,
  ]);
}

/**
 * The attempt for a Generate click.
 *
 * `unresolved` is the attempt whose outcome is still unknown (e.g. the network
 * dropped and retries were exhausted). If the user asks for exactly the same
 * request again, that click IS a retry of the possibly-delivered request, so it
 * reuses the key. A different request — or any click after the previous attempt
 * settled (callers pass `null`) — gets a brand-new key, even for an identical
 * prompt. The payload is frozen so later form edits can never leak into a retry.
 */
export function attemptFor(
  payload: GatewayGenerateRequest,
  unresolved: GenerationAttempt | null,
): GenerationAttempt {
  const signature = requestSignature(payload);
  if (unresolved && unresolved.signature === signature) return unresolved;
  const frozen: GatewayGenerateRequest = Object.freeze({
    ...payload,
    model_ids: payload.model_ids ? [...payload.model_ids] : payload.model_ids,
  });
  if (frozen.model_ids) Object.freeze(frozen.model_ids);
  return Object.freeze({ key: newIdempotencyKey(), payload: frozen, signature });
}

/** Ambiguous outcomes — the request may have reached the server — are retried
 *  with the SAME key. Definitive answers (4xx: validation, auth, permission,
 *  conflict, plan limit) are never retried automatically. */
export function isAmbiguousFailure(err: unknown): boolean {
  if (err instanceof ApiError) return err.status >= 500 || err.status === 408;
  return true; // network failure, connection reset, client timeout (AbortError)
}

export function parseRetryAfter(header: string | null): number {
  if (header && /^\d+$/.test(header.trim())) {
    const seconds = Number.parseInt(header.trim(), 10);
    return Math.min(POLL_MAX_INTERVAL_S, Math.max(POLL_MIN_INTERVAL_S, seconds));
  }
  return POLL_DEFAULT_INTERVAL_S; // absent or HTTP-date form
}

export function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal?.removeEventListener("abort", done);
      resolve();
    }
    signal?.addEventListener("abort", done, { once: true });
  });
}

export interface SubmitDeps {
  submit: (
    payload: GatewayGenerateRequest,
    opts: { idempotencyKey: string; signal?: AbortSignal },
  ) => Promise<GatewaySubmission>;
  /** Aborted when the owning component unmounts: stops retries (never starts one). */
  lifecycle?: AbortSignal;
  onRetry?: (attemptNumber: number) => void;
  sleepFn?: (ms: number, signal?: AbortSignal) => Promise<void>;
  timeoutMs?: number;
  maxAttempts?: number;
  delaysMs?: readonly number[];
}

/**
 * Send one logical request, retrying ONLY ambiguous failures, a bounded number of
 * times, always with the attempt's original key and payload.
 *
 * Throws the server's error for definitive rejections, SubmissionUnconfirmedError
 * when every try was ambiguous (the request may exist server-side — check again
 * with the same attempt, never with a new key), and GenerationCancelledError when
 * the lifecycle ended.
 */
export async function submitAttempt(
  attempt: GenerationAttempt,
  deps: SubmitDeps,
): Promise<GatewaySubmission> {
  const maxAttempts = deps.maxAttempts ?? SUBMIT_MAX_ATTEMPTS;
  const delays = deps.delaysMs ?? SUBMIT_RETRY_DELAYS_MS;
  const wait = deps.sleepFn ?? sleep;
  for (let tryNumber = 1; ; tryNumber += 1) {
    if (deps.lifecycle?.aborted) throw new GenerationCancelledError();
    const timeout = new AbortController();
    const timer = setTimeout(() => timeout.abort(), deps.timeoutMs ?? SUBMIT_TIMEOUT_MS);
    try {
      return await deps.submit(attempt.payload, {
        idempotencyKey: attempt.key,
        signal: timeout.signal,
      });
    } catch (err) {
      if (deps.lifecycle?.aborted) throw new GenerationCancelledError();
      if (!isAmbiguousFailure(err)) throw err;
      if (tryNumber >= maxAttempts) throw new SubmissionUnconfirmedError(err);
      deps.onRetry?.(tryNumber);
      await wait(delays[Math.min(tryNumber - 1, delays.length - 1)] ?? 1_000, deps.lifecycle);
    } finally {
      clearTimeout(timer);
    }
  }
}

export type PollOutcome =
  | { kind: "settled"; job: GatewayJob } // a genuinely terminal status
  | { kind: "paused" } // window elapsed while still running/recovering — NOT a failure
  | { kind: "lost" } // the job is no longer visible to this user (401/403/404)
  | { kind: "cancelled" };

export interface PollDeps {
  poll: (location: string | null, jobId: string) => Promise<GatewayJob>;
  signal: AbortSignal;
  onCheck?: () => void;
  /** Every non-terminal state observed (e.g. `recovering`), so the UI can show it. */
  onUpdate?: (job: GatewayJob) => void;
  sleepFn?: (ms: number, signal?: AbortSignal) => Promise<void>;
  now?: () => number;
  windowMs?: number;
}

/**
 * Check a job until it reaches a genuinely TERMINAL status (CS-4.1b.5.1 F3:
 * `recovering` and unknown statuses are not terminal — recovery can still finish
 * successfully), the bounded window elapses, or the caller cancels. Read-only: it
 * only ever GETs the job and can never submit a generation. Waits `Retry-After`
 * (clamped) before each check. Transient check failures are tolerated within the
 * window; losing access ends it.
 */
export async function pollUntilSettled(
  jobId: string,
  location: string | null,
  retryAfter: string | null,
  deps: PollDeps,
): Promise<PollOutcome> {
  const intervalMs = parseRetryAfter(retryAfter) * 1_000;
  const wait = deps.sleepFn ?? sleep;
  const now = deps.now ?? Date.now;
  const deadline = now() + (deps.windowMs ?? POLL_WINDOW_MS);
  for (;;) {
    if (deps.signal.aborted) return { kind: "cancelled" };
    await wait(intervalMs, deps.signal);
    if (deps.signal.aborted) return { kind: "cancelled" };
    deps.onCheck?.();
    try {
      const job = await deps.poll(location, jobId);
      if (isTerminalJobStatus(job.status)) return { kind: "settled", job };
      deps.onUpdate?.(job);
    } catch (err) {
      if (err instanceof ApiError && [401, 403, 404].includes(err.status)) {
        return { kind: "lost" };
      }
      // transient (network / 5xx): keep checking within the window
    }
    if (now() >= deadline) return { kind: "paused" };
  }
}
