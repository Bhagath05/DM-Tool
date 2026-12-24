/**
 * CS-4.1b.4 — gateway client at the fetch boundary: the `Idempotency-Key` header,
 * response metadata (201/200/202, Location, Retry-After, replayed), and strict
 * validation of the polling URL. `globalThis.fetch` is stubbed; no real API calls.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, api, resolveGatewayPollPath } from "./api";
import { __resetActiveTenantHeadersForTests, setActiveTenantHeaders } from "./tenant";

const API = "http://localhost:8000"; // API_URL default in tests
const JOB_ID = "3f2b8c1e-7d4a-4f6b-9c0e-1a2b3c4d5e6f";
const CANONICAL = `/api/v1/creative/gateway/generations/${JOB_ID}`;
const KEY = "9b1d6c3e-2f4a-4b8c-8d7e-6f5a4b3c2d1e";
const PAYLOAD = {
  mode: "auto" as const,
  task: "image.generate" as const,
  prompt: "a latte on a wooden table",
  model_ids: null,
  aspect_ratio: "1:1",
  resolution: "standard",
};

function jobBody(extra: Record<string, unknown> = {}) {
  return {
    id: JOB_ID, mode: "auto", task: "image.generate", status: "succeeded",
    explanation: null, results: [], error_message: null, created_at: null, ...extra,
  };
}

function respond(body: unknown, status: number, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  __resetActiveTenantHeadersForTests();
  fetchMock = vi.fn();
  globalThis.fetch = fetchMock as unknown as typeof globalThis.fetch;
});

afterEach(() => {
  __resetActiveTenantHeadersForTests();
  vi.restoreAllMocks();
});

function lastCall(): { url: string; init: RequestInit; headers: Headers } {
  const call = fetchMock.mock.calls.at(-1);
  if (!call) throw new Error("fetch was not called");
  const init = call[1] as RequestInit;
  return { url: String(call[0]), init, headers: new Headers(init.headers) };
}

describe("creativeGateway.submit", () => {
  it("sends exactly one Idempotency-Key header and the unchanged payload", async () => {
    setActiveTenantHeaders({ organization_id: "org-1", brand_id: "brand-1" });
    fetchMock.mockResolvedValueOnce(respond(jobBody({ replayed: false }), 201));
    await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY });
    const { url, init, headers } = lastCall();
    expect(url).toBe(`${API}/api/v1/creative/gateway/generations`);
    expect(init.method).toBe("POST");
    expect(headers.get("Idempotency-Key")).toBe(KEY);
    expect(headers.has("X-Idempotency-Key")).toBe(false); // no redundant variant
    expect(JSON.parse(String(init.body))).toEqual(PAYLOAD); // payload unchanged
    expect(headers.get("X-Organization-Id")).toBe("org-1"); // tenant scoping intact
    expect(init.credentials).toBe("include");
  });

  it("never puts the key in the URL", async () => {
    fetchMock.mockResolvedValueOnce(respond(jobBody({ replayed: false }), 201));
    await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY });
    expect(lastCall().url).not.toContain(KEY);
  });

  it("returns a created job (201, replayed=false) with no polling metadata", async () => {
    fetchMock.mockResolvedValueOnce(respond(jobBody({ replayed: false }), 201));
    const result = await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY });
    expect(result.httpStatus).toBe(201);
    expect(result.job.replayed).toBe(false);
    expect(result.location).toBeNull();
    expect(result.retryAfter).toBeNull();
  });

  it("returns a settled replay (200, replayed=true)", async () => {
    fetchMock.mockResolvedValueOnce(respond(jobBody({ replayed: true }), 200));
    const result = await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY });
    expect(result.httpStatus).toBe(200);
    expect(result.job.replayed).toBe(true);
  });

  it("exposes Location and Retry-After for a running replay (202)", async () => {
    fetchMock.mockResolvedValueOnce(respond(
      jobBody({ replayed: true, status: "running" }), 202,
      { Location: CANONICAL, "Retry-After": "2" },
    ));
    const result = await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY });
    expect(result.httpStatus).toBe(202);
    expect(result.location).toBe(CANONICAL);
    expect(result.retryAfter).toBe("2");
    expect(result.job.status).toBe("running");
  });

  it("keeps the server's error code available for the UI", async () => {
    fetchMock.mockResolvedValueOnce(respond(
      { detail: "This request key was already used.", code: "idempotency_key_reused" }, 409,
    ));
    const err = await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY }).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(409);
    expect((err.body as { code: string }).code).toBe("idempotency_key_reused");
  });

  it.each(["", "short", "has spaces in the key!!", "x".repeat(101)])(
    "refuses to send a malformed key (%j) — no request is made",
    async (bad) => {
      await expect(api.creativeGateway.submit(PAYLOAD, { idempotencyKey: bad })).rejects.toThrow();
      expect(fetchMock).not.toHaveBeenCalled();
    },
  );

  it("passes the abort signal through for client timeouts", async () => {
    fetchMock.mockResolvedValueOnce(respond(jobBody({ replayed: false }), 201));
    const controller = new AbortController();
    await api.creativeGateway.submit(PAYLOAD, { idempotencyKey: KEY, signal: controller.signal });
    expect(lastCall().init.signal).toBe(controller.signal);
  });
});

describe("resolveGatewayPollPath", () => {
  it.each([
    [CANONICAL, true],
    [`${API}${CANONICAL}`, true],
    [CANONICAL.toUpperCase().replace("/API/V1/CREATIVE/GATEWAY/GENERATIONS", "/api/v1/creative/gateway/generations"), true],
  ])("accepts the job's own endpoint on the API origin (%s)", (location, trusted) => {
    expect(resolveGatewayPollPath(location, JOB_ID)).toEqual({ path: CANONICAL, fromLocation: trusted });
  });

  it.each([
    `https://evil.example${CANONICAL}`,
    `//evil.example${CANONICAL}`,
    `${API.replace("8000", "9000")}${CANONICAL}`,
    `/api/v1/creative/gateway/generations/00000000-0000-4000-8000-000000000000`,
    "/api/v1/admin/users",
    `${CANONICAL}?redirect=https://evil.example`,
    `${CANONICAL}#frag`,
    `http://user:pw@localhost:8000${CANONICAL}`,
    "javascript:alert(1)",
    "not a url at all ::::",
  ])("rejects an unexpected Location (%s) and falls back to the canonical path", (location) => {
    expect(resolveGatewayPollPath(location, JOB_ID)).toEqual({ path: CANONICAL, fromLocation: false });
  });

  it("uses the canonical path when no Location was sent", () => {
    expect(resolveGatewayPollPath(null, JOB_ID)).toEqual({ path: CANONICAL, fromLocation: false });
  });

  it("refuses a job id that is not a UUID", () => {
    expect(() => resolveGatewayPollPath(null, "../../admin")).toThrow();
  });
});

describe("creativeGateway.pollJob", () => {
  it("polls through the tenant-scoped client, never the untrusted host", async () => {
    setActiveTenantHeaders({ organization_id: "org-1", brand_id: "brand-1" });
    fetchMock.mockResolvedValueOnce(respond(jobBody({ status: "running" }), 200));
    await api.creativeGateway.pollJob(`https://evil.example${CANONICAL}`, JOB_ID);
    const { url, init, headers } = lastCall();
    expect(url).toBe(`${API}${CANONICAL}`);
    expect(url).not.toContain("evil.example");
    expect(init.method ?? "GET").toBe("GET");
    expect(headers.get("X-Brand-Id")).toBe("brand-1");
    expect(init.credentials).toBe("include");
  });

  it("polls a valid relative Location against the configured API origin", async () => {
    fetchMock.mockResolvedValueOnce(respond(jobBody(), 200));
    const polled = await api.creativeGateway.pollJob(CANONICAL, JOB_ID);
    expect(lastCall().url).toBe(`${API}${CANONICAL}`);
    expect(polled.status).toBe("succeeded");
  });

  it("makes no request for an invalid job id", async () => {
    await expect(api.creativeGateway.pollJob(null, "../../etc")).rejects.toThrow();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
