/**
 * P0-6B — deep-link / refresh reliability.
 *
 * On a cold mount the provider must NOT hijack a valid authenticated route back
 * to the default landing: `suggested_route="/dashboard"` is a LANDING hint, not
 * a routing requirement. A genuine requirement (`/orgs/select`) still redirects.
 */

import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const pushSpy = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushSpy, replace: vi.fn(), refresh: vi.fn(), back: vi.fn(), forward: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/lib/api", () => ({ api: { me: vi.fn() } }));
vi.mock("@/lib/sentry-tenant", () => ({
  setSentryTenant: vi.fn(),
  clearSentryTenant: vi.fn(),
  captureApiError: vi.fn(),
}));

import { api } from "@/lib/api";
import { __resetActiveTenantHeadersForTests, type MeResponse } from "@/lib/tenant";

import { TenantProvider, useTenant } from "./tenant-provider";

const meMock = api.me as unknown as ReturnType<typeof vi.fn>;

function makeMe(suggested_route: MeResponse["suggested_route"]): MeResponse {
  return {
    user: {
      id: "u1", clerk_user_id: "c1", email: "u@x.co", display_name: null,
      avatar_url: null, status: "active", last_seen_at: null, created_at: "2026-01-01T00:00:00Z",
    },
    memberships: [
      {
        organization: { id: "org-1", slug: "org-1", name: "Org One", status: "active", member_count: 1, brand_count: 1 },
        role_slugs: ["admin"], permissions: ["content.create"],
        brands: [{ id: "brand-1", slug: "b1", name: "Brand One", status: "active" }],
        last_active_brand_id: "brand-1", joined_at: "2026-01-01T00:00:00Z",
      },
    ],
    active: {
      organization_id: "org-1", brand_id: "brand-1",
      role_slugs: ["admin"], permissions: ["content.create"],
    },
    suggested_route,
  };
}

function Probe() {
  const { status } = useTenant();
  return <div data-testid="status">{status}</div>;
}

beforeEach(() => {
  __resetActiveTenantHeadersForTests();
  pushSpy.mockClear();
  meMock.mockReset();
  window.history.pushState({}, "", "/ai"); // user deep-linked to an inner route
});

afterEach(() => {
  window.history.pushState({}, "", "/");
});

describe("deep-link / refresh does not bounce to the default landing", () => {
  it("does NOT redirect when suggested_route is /dashboard and we're on a valid inner route", async () => {
    meMock.mockResolvedValue(makeMe("/dashboard"));
    render(
      <TenantProvider enforceSuggestedRoute>
        <Probe />
      </TenantProvider>,
    );
    await waitFor(() => expect(screen.getByTestId("status")).toHaveTextContent("ready"));
    // The user stays on /ai — no hijack to /dashboard.
    expect(pushSpy).not.toHaveBeenCalled();
  });

  it("STILL redirects for a genuine requirement (/orgs/select)", async () => {
    meMock.mockResolvedValue(makeMe("/orgs/select"));
    render(
      <TenantProvider enforceSuggestedRoute>
        <Probe />
      </TenantProvider>,
    );
    await waitFor(() => expect(pushSpy).toHaveBeenCalledWith("/orgs/select"));
  });
});
