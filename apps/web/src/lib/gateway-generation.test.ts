/**
 * CS-4.1b.4 — gateway request idempotency (client side): key lifecycle, bounded
 * same-key retries, and bounded read-only polling. Pure unit tests — the network,
 * clock and sleeps are injected; no real API or provider calls.
 */

import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, type GatewayGenerateRequest, type GatewayJob, type GatewaySubmission } from "./api";
import {
  GenerationCancelledError,
  POLL_DEFAULT_INTERVAL_S,
  POLL_WINDOW_MS,
  SUBMIT_MAX_ATTEMPTS,
  SubmissionUnconfirmedError,
  attemptFor,
  isAmbiguousFailure,
  newIdempotencyKey,
  parseRetryAfter,
  pollUntilSettled,
  requestSignature,
  submitAttempt,
} from "./gateway-generation";

const KEY_RULE = /^[A-Za-z0-9_-]{16,100}$/; // what the server accepts
const JOB_ID = "3f2b8c1e-7d4a-4f6b-9c0e-1a2b3c4d5e6f";

function payload(overrides: Partial<GatewayGenerateRequest> = {}): GatewayGenerateRequest {
  return {
    mode: "auto",
    task: "image.generate",
    prompt: "a latte on a wooden table",
    model_ids: null,
    aspect_ratio: "1:1",
    resolution: "standard",
    ...overrides,
  };
}

function job(status: string): GatewayJob {
  return {
    id: JOB_ID, mode: "auto", task: "image.generate", status, explanation: null,
    results: [], error_message: null, created_at: null,
  };
}

function submission(status: string, httpStatus = 201, replayed = false): GatewaySubmission {
  return { job: { ...job(status), replayed }, httpStatus, location: null, retryAfter: null };
}

const noSleep = vi.fn(async () => undefined);

afterEach(() => {
  vi.unstubAllGlobals();
  noSleep.mockClear();
});

// =========================================================================
//  Key generation
// =========================================================================
describe("newIdempotencyKey", () => {
  it("is unique and matches the server's key rule", () => {
    const keys = new Set(Array.from({ length: 500 }, () => newIdempotencyKey()));
    expect(keys.size).toBe(500);
    for (const key of keys) expect(key).toMatch(KEY_RULE);
  });

  it("uses the browser's cryptographic UUID generator", () => {
    const spy = vi.spyOn(globalThis.crypto, "randomUUID");
    newIdempotencyKey();
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("falls back to getRandomValues, never to a predictable source", () => {
    const getRandomValues = vi.fn((a: Uint8Array) => a.fill(7));
    vi.stubGlobal("crypto", { getRandomValues });
    const random = vi.spyOn(Math, "random");
    const key = newIdempotencyKey();
    expect(getRandomValues).toHaveBeenCalled();
    expect(key).toMatch(KEY_RULE);
    expect(random).not.toHaveBeenCalled();
  });

  it("refuses to mint a key without secure randomness", () => {
    vi.stubGlobal("crypto", undefined);
    expect(() => newIdempotencyKey()).toThrow(/secure random/i);
  });
});

// =========================================================================
//  Key lifecycle + payload binding
// =========================================================================
describe("attemptFor", () => {
  it("a new action gets a fresh key", () => {
    const attempt = attemptFor(payload(), null);
    expect(attempt.key).toMatch(KEY_RULE);
  });

  it("separate new actions with an identical prompt still get different keys", () => {
    const first = attemptFor(payload(), null);
    const second = attemptFor(payload(), null); // previous attempt settled → null
    expect(second.key).not.toBe(first.key);
  });

  it("re-asking for the identical request while unresolved reuses the key (it is a retry)", () => {
    const unresolved = attemptFor(payload(), null);
    expect(attemptFor(payload(), unresolved)).toBe(unresolved);
  });

  it("a materially different request never reuses an unresolved key", () => {
    const unresolved = attemptFor(payload(), null);
    for (const change of [
      { prompt: "a blue shoe" },
      { aspect_ratio: "16:9" },
      { mode: "manual" as const, model_ids: ["gpt-image-2.6-sunburst"] },
      { resolution: "hd" },
    ]) {
      expect(attemptFor(payload(change), unresolved).key).not.toBe(unresolved.key);
    }
  });

  it("freezes the payload so later form edits cannot leak into a retry", () => {
    const source = payload({ mode: "compare", model_ids: ["a", "b"] });
    const attempt = attemptFor(source, null);
    source.prompt = "edited after click";
    source.model_ids!.push("c");
    expect(attempt.payload.prompt).toBe("a latte on a wooden table");
    expect(attempt.payload.model_ids).toEqual(["a", "b"]);
    expect(Object.isFrozen(attempt.payload)).toBe(true);
    expect(Object.isFrozen(attempt.payload.model_ids)).toBe(true);
  });

  it("the signature ignores object key order but not values", () => {
    const reordered = { resolution: "standard", aspect_ratio: "1:1", model_ids: null,
      prompt: "a latte on a wooden table", task: "image.generate" as const, mode: "auto" as const };
    expect(requestSignature(reordered)).toBe(requestSignature(payload()));
    expect(requestSignature(payload({ prompt: "x" }))).not.toBe(requestSignature(payload()));
  });
});

// =========================================================================
//  Retry policy
// =========================================================================
describe("isAmbiguousFailure", () => {
  it("treats network errors, timeouts and 5xx as possibly-delivered", () => {
    expect(isAmbiguousFailure(new TypeError("Failed to fetch"))).toBe(true);
    expect(isAmbiguousFailure(new DOMException("aborted", "AbortError"))).toBe(true);
    for (const status of [500, 502, 503, 504, 408]) {
      expect(isAmbiguousFailure(new ApiError("x", status, null))).toBe(true);
    }
  });

  it("never retries definitive answers", () => {
    for (const status of [400, 401, 403, 404, 409, 422, 429]) {
      expect(isAmbiguousFailure(new ApiError("x", status, null))).toBe(false);
    }
  });
});

describe("submitAttempt", () => {
  it("sends the attempt's key with its exact payload", async () => {
    const attempt = attemptFor(payload(), null);
    const submit = vi.fn().mockResolvedValue(submission("succeeded"));
    await submitAttempt(attempt, { submit, sleepFn: noSleep });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit.mock.calls[0][0]).toBe(attempt.payload);
    expect(submit.mock.calls[0][1].idempotencyKey).toBe(attempt.key);
  });

  it("a network failure is retried with the ORIGINAL key and payload", async () => {
    const attempt = attemptFor(payload(), null);
    const onRetry = vi.fn();
    const submit = vi.fn()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(submission("succeeded", 200, true));
    const result = await submitAttempt(attempt, { submit, sleepFn: noSleep, onRetry });
    expect(result.job.replayed).toBe(true);
    expect(submit).toHaveBeenCalledTimes(2);
    for (const [sentPayload, opts] of submit.mock.calls) {
      expect(opts.idempotencyKey).toBe(attempt.key);
      expect(sentPayload).toBe(attempt.payload);
    }
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(noSleep).toHaveBeenCalledWith(1_000, undefined);
  });

  it("an ambiguous client timeout does not mint a fresh key", async () => {
    const attempt = attemptFor(payload(), null);
    const submit = vi.fn()
      .mockImplementationOnce((_p, opts: { signal: AbortSignal }) =>
        new Promise((_resolve, reject) => {
          opts.signal.addEventListener("abort", () =>
            reject(new DOMException("timed out", "AbortError")));
        }))
      .mockResolvedValueOnce(submission("succeeded"));
    await submitAttempt(attempt, { submit, sleepFn: noSleep, timeoutMs: 5 });
    expect(submit).toHaveBeenCalledTimes(2);
    expect(new Set(submit.mock.calls.map((c) => c[1].idempotencyKey))).toEqual(new Set([attempt.key]));
  });

  it("retries are bounded, then the outcome is reported as unconfirmed", async () => {
    const attempt = attemptFor(payload(), null);
    const submit = vi.fn().mockRejectedValue(new ApiError("down", 503, null));
    await expect(submitAttempt(attempt, { submit, sleepFn: noSleep }))
      .rejects.toBeInstanceOf(SubmissionUnconfirmedError);
    expect(submit).toHaveBeenCalledTimes(SUBMIT_MAX_ATTEMPTS);
    expect(new Set(submit.mock.calls.map((c) => c[1].idempotencyKey)).size).toBe(1);
  });

  it.each([400, 403, 409, 422, 429])("a %i is never retried automatically", async (status) => {
    const submit = vi.fn().mockRejectedValue(new ApiError("no", status, null));
    await expect(submitAttempt(attemptFor(payload(), null), { submit, sleepFn: noSleep }))
      .rejects.toMatchObject({ status });
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("an ended lifecycle stops retrying and never sends again", async () => {
    const lifecycle = new AbortController();
    const submit = vi.fn().mockImplementation(async () => {
      lifecycle.abort(); // e.g. the user navigated away mid-request
      throw new TypeError("Failed to fetch");
    });
    await expect(submitAttempt(attemptFor(payload(), null), {
      submit, sleepFn: noSleep, lifecycle: lifecycle.signal,
    })).rejects.toBeInstanceOf(GenerationCancelledError);
    expect(submit).toHaveBeenCalledTimes(1);
  });
});

// =========================================================================
//  Polling
// =========================================================================
describe("parseRetryAfter", () => {
  it("honours integer seconds within sane bounds", () => {
    expect(parseRetryAfter("2")).toBe(2);
    expect(parseRetryAfter(" 3 ")).toBe(3);
    expect(parseRetryAfter("0")).toBe(1);
    expect(parseRetryAfter("120")).toBe(30);
  });

  it("falls back to the default for absent or non-integer values", () => {
    for (const value of [null, "", "-1", "1.5", "Wed, 21 Oct 2015 07:28:00 GMT"]) {
      expect(parseRetryAfter(value)).toBe(POLL_DEFAULT_INTERVAL_S);
    }
  });
});

function fakeClock() {
  let t = 0;
  return {
    now: () => t,
    sleepFn: vi.fn(async (ms: number) => {
      t += ms;
    }),
  };
}

describe("pollUntilSettled", () => {
  it("waits Retry-After before each check and stops at the first settled state", async () => {
    const clock = fakeClock();
    const poll = vi.fn()
      .mockResolvedValueOnce(job("running"))
      .mockResolvedValueOnce(job("succeeded"));
    const outcome = await pollUntilSettled(JOB_ID, "/loc", "5", {
      poll, signal: new AbortController().signal, ...clock,
    });
    expect(outcome).toEqual({ kind: "settled", job: job("succeeded") });
    expect(poll).toHaveBeenCalledTimes(2);
    expect(poll).toHaveBeenCalledWith("/loc", JOB_ID);
    expect(clock.sleepFn.mock.calls.map((c) => c[0])).toEqual([5_000, 5_000]);
  });

  it.each(["succeeded", "partial", "failed", "outcome_unknown"])(
    "treats the terminal status %s as settled (no more checks)", async (status) => {
      const poll = vi.fn().mockResolvedValue(job(status));
      const outcome = await pollUntilSettled(JOB_ID, null, "2", {
        poll, signal: new AbortController().signal, ...fakeClock(),
      });
      expect(outcome.kind).toBe("settled");
      expect(poll).toHaveBeenCalledTimes(1);
    },
  );

  // CS-4.1b.5.1 (F3) — recovery can still succeed or fail, so it must keep monitoring.
  it.each([
    ["succeeded", ["running", "recovering", "succeeded"]],
    ["failed", ["running", "recovering", "failed"]],
    ["outcome_unknown", ["recovering", "recovering", "outcome_unknown"]],
  ])("keeps checking through recovering until it is terminal (→ %s)", async (final, sequence) => {
    const poll = vi.fn();
    for (const s of sequence) poll.mockResolvedValueOnce(job(s));
    const onUpdate = vi.fn();
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, onUpdate, signal: new AbortController().signal, ...fakeClock(),
    });
    expect(outcome).toEqual({ kind: "settled", job: job(final) });
    expect(poll).toHaveBeenCalledTimes(sequence.length);
    // Every non-terminal state is reported (so the UI can show it); the terminal one is not.
    expect(onUpdate.mock.calls.map(([j]) => (j as GatewayJob).status)).toEqual(sequence.slice(0, -1));
  });

  it("treats an unknown future status as non-terminal: keeps checking, never 'settled'", async () => {
    const poll = vi.fn()
      .mockResolvedValueOnce(job("reticulating"))
      .mockResolvedValueOnce(job("succeeded"));
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: new AbortController().signal, ...fakeClock(),
    });
    expect(outcome).toEqual({ kind: "settled", job: job("succeeded") });
    expect(poll).toHaveBeenCalledTimes(2);
  });

  it("a recovery outlasting the window pauses (not a failure) within the same bound", async () => {
    const poll = vi.fn().mockResolvedValue(job("recovering"));
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: new AbortController().signal, ...fakeClock(),
    });
    expect(outcome).toEqual({ kind: "paused" });
    expect(poll).toHaveBeenCalledTimes(POLL_WINDOW_MS / 2_000); // unchanged 3-minute window
  });

  it.each([401, 403, 404])("losing access during recovery stops checking (%i)", async (status) => {
    const poll = vi.fn()
      .mockResolvedValueOnce(job("recovering"))
      .mockRejectedValueOnce(new ApiError("gone", status, null));
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: new AbortController().signal, ...fakeClock(),
    });
    expect(outcome).toEqual({ kind: "lost" });
    expect(poll).toHaveBeenCalledTimes(2);
  });

  it("is bounded: pauses when the window elapses, without implying failure", async () => {
    const poll = vi.fn().mockResolvedValue(job("running"));
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: new AbortController().signal, ...fakeClock(), windowMs: 10_000,
    });
    expect(outcome).toEqual({ kind: "paused" });
    expect(poll).toHaveBeenCalledTimes(5); // 10 s / 2 s
  });

  it("tolerates transient check failures within the window", async () => {
    const poll = vi.fn()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockRejectedValueOnce(new ApiError("busy", 503, null))
      .mockResolvedValueOnce(job("succeeded"));
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: new AbortController().signal, ...fakeClock(),
    });
    expect(outcome.kind).toBe("settled");
  });

  it.each([401, 403, 404])("stops when access is lost (%i)", async (status) => {
    const poll = vi.fn().mockRejectedValue(new ApiError("gone", status, null));
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: new AbortController().signal, ...fakeClock(),
    });
    expect(outcome).toEqual({ kind: "lost" });
    expect(poll).toHaveBeenCalledTimes(1);
  });

  it("stops immediately when cancelled", async () => {
    const controller = new AbortController();
    const poll = vi.fn().mockImplementation(async () => {
      controller.abort(); // e.g. the component unmounted
      return job("running");
    });
    const outcome = await pollUntilSettled(JOB_ID, null, "2", {
      poll, signal: controller.signal, ...fakeClock(),
    });
    expect(outcome).toEqual({ kind: "cancelled" });
    expect(poll).toHaveBeenCalledTimes(1);
  });
});
