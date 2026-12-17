/**
 * P0-5E.4 — variant comparison + selection + human-approval experience tests.
 *
 * The component consumes the authoritative `selectable_variants` set, selects via
 * the real API, requests approval for the persisted selection, and drives the
 * generic approval decision APIs — never optimistically, never publishing. These
 * tests pin the comparison grid, selection, approval request, reviewer decisions,
 * self-approval restriction, stale-approval handling, and error paths.
 */

import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ApprovalView, CreativeRecommendationView } from "@/lib/api";

const listMock = vi.fn();
const approveMock = vi.fn();
const rejectMock = vi.fn();
const executeMock = vi.fn();
const selectVariantMock = vi.fn();
const requestApprovalMock = vi.fn();

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual, // keep the real ApiError (used for instanceof + status)
    api: {
      jobs: {
        selectVariant: (j: string, k: string) => selectVariantMock(j, k),
        requestApproval: (j: string) => requestApprovalMock(j),
      },
      agentActions: {
        list: (...a: unknown[]) => listMock(...a),
        approve: (id: string, r?: string) => approveMock(id, r),
        reject: (id: string, r?: string) => rejectMock(id, r),
        execute: (id: string) => executeMock(id),
      },
    },
  };
});

let currentTenant: unknown = null;
vi.mock("@/components/tenant-provider", () => ({
  useTenantOptional: () => currentTenant,
}));

import { ApiError } from "@/lib/api";

import { CreativeVariantApproval } from "./creative-variant-approval";

function tenant(perms: string[], userId = "user-self") {
  return { can: (s: string) => perms.includes(s), user: { id: userId } };
}

function view(o: Partial<CreativeRecommendationView> = {}): CreativeRecommendationView {
  return {
    id: "cr-1",
    generation_job_id: "job-1",
    result_ref: { kind: "content", id: "a1" },
    advisor_recommendation_id: "ar-1",
    verdict: "OK",
    recommendation: null,
    reason: null,
    next_action: null,
    confidence: null,
    evidence: [],
    confidence_reason: null,
    evidence_source: null,
    assumptions: [],
    limitations: [],
    expected_result: null,
    business_impact_category: null,
    impact_metric: null,
    impact_horizon: null,
    impact_basis: null,
    recommended_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.primary" },
    selected_variant: null,
    alternatives: [],
    selectable_variants: [
      { variant_key: "output.primary", label: "Primary", preview: "Book now" },
      { variant_key: "output.cta_variants.0", label: "CTA variant 1", preview: "Get a quote" },
      { variant_key: "output.cta_variants.1", label: "CTA variant 2", preview: null },
    ],
    human_approval_required: true,
    approval_status: "not_required",
    approval_reference: null,
    status: "ready",
    version: 1,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...o,
  };
}

function approval(o: Partial<ApprovalView> = {}): ApprovalView {
  return {
    id: "ap-1",
    tool_name: "publish_creative_variant",
    operation_class: "consequential",
    status: "pending",
    arguments: { generation_job_id: "job-1", variant_key: "output.primary" },
    action_fingerprint: "fp",
    autonomy_action_type: "social_publishing",
    policy_mode: null,
    reason: null,
    expected_effect: null,
    requested_by_user_id: "user-requester",
    decided_by_user_id: null,
    decided_at: null,
    decision_reason: null,
    expires_at: "2099-01-01T00:00:00Z",
    executed_at: null,
    result: {},
    created_at: "2026-01-02T00:00:00Z",
    updated_at: "2026-01-02T00:00:00Z",
    approval_required: true,
    ...o,
  };
}

function renderIt(
  v: CreativeRecommendationView = view(),
  onChange = vi.fn(),
) {
  render(
    <CreativeVariantApproval recommendation={v} jobId="job-1" onRecommendationChange={onChange} />,
  );
  return { onChange };
}

beforeEach(() => {
  currentTenant = null;
  listMock.mockResolvedValue({ items: [] });
});

afterEach(() => {
  vi.clearAllMocks();
});

// ---------------------------------------------------------------------
//  Variant comparison
// ---------------------------------------------------------------------
describe("variant comparison", () => {
  it("renders every supported variant with its backend label and safe preview", async () => {
    renderIt();
    expect(await screen.findByText("Primary")).toBeInTheDocument();
    expect(screen.getByText("CTA variant 1")).toBeInTheDocument();
    expect(screen.getByText("CTA variant 2")).toBeInTheDocument();
    expect(screen.getByText("Book now")).toBeInTheDocument();
    expect(screen.getByText("Get a quote")).toBeInTheDocument();
    // Null preview → honest placeholder, never fabricated content.
    expect(screen.getByText(/no preview available/i)).toBeInTheDocument();
  });

  it("badges the AI-recommended variant and the user selection distinctly", async () => {
    renderIt(view({ selected_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.cta_variants.0" } }));
    expect(await screen.findByText("AI pick")).toBeInTheDocument();
    expect(screen.getByText("Your choice")).toBeInTheDocument();
  });

  it("shows a clear no-selection state", async () => {
    renderIt();
    expect(await screen.findByText(/haven't chosen a version yet/i)).toBeInTheDocument();
  });

  it("shows honest single-version copy for an empty selectable set", async () => {
    renderIt(view({ selectable_variants: [], recommended_variant: null }));
    expect(await screen.findByText(/single version/i)).toBeInTheDocument();
  });

  it("is backward-compatible when selectable_variants is missing", async () => {
    const v = view();
    delete (v as { selectable_variants?: unknown }).selectable_variants;
    renderIt(v);
    expect(await screen.findByText(/single version/i)).toBeInTheDocument();
  });

  it("renders read-only (no API calls) without a tenant", async () => {
    renderIt();
    await screen.findByText("Primary");
    expect(listMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("radio")).not.toBeInTheDocument(); // not selectable read-only
  });
});

// ---------------------------------------------------------------------
//  Selection
// ---------------------------------------------------------------------
describe("variant selection", () => {
  beforeEach(() => {
    currentTenant = tenant(["content.edit"]);
  });

  it("selects via the real API with the exact server key and refreshes authoritative state", async () => {
    selectVariantMock.mockResolvedValue(view());
    const { onChange } = renderIt();
    await screen.findByText("CTA variant 1");
    await userEvent.click(screen.getByRole("radio", { name: /CTA variant 1/i }));
    await waitFor(() => expect(selectVariantMock).toHaveBeenCalledWith("job-1", "output.cta_variants.0"));
    expect(onChange).toHaveBeenCalledTimes(1); // authoritative refetch, not optimistic
  });

  it("preserves the creative and shows a recoverable error on failure (422)", async () => {
    selectVariantMock.mockRejectedValue(new ApiError("bad", 422, null));
    renderIt();
    await userEvent.click(await screen.findByRole("radio", { name: /CTA variant 1/i }));
    expect(await screen.findByText(/isn't available for this creative/i)).toBeInTheDocument();
    // Creative/comparison still present.
    expect(screen.getByText("Primary")).toBeInTheDocument();
  });

  it("surfaces a permission error on 403", async () => {
    selectVariantMock.mockRejectedValue(new ApiError("forbidden", 403, null));
    renderIt();
    await userEvent.click(await screen.findByRole("radio", { name: /CTA variant 1/i }));
    expect(await screen.findByText(/don't have permission to choose/i)).toBeInTheDocument();
  });

  it("prevents duplicate submissions while a selection is in flight", async () => {
    let resolve!: (v: unknown) => void;
    selectVariantMock.mockImplementation(() => new Promise((r) => (resolve = r)));
    renderIt();
    const card = await screen.findByRole("radio", { name: /CTA variant 1/i });
    await userEvent.click(card);
    await userEvent.click(card); // second click while saving
    await userEvent.click(screen.getByRole("radio", { name: /CTA variant 2/i }));
    resolve(view());
    await waitFor(() => expect(selectVariantMock).toHaveBeenCalledTimes(1));
  });
});

// ---------------------------------------------------------------------
//  Approval request
// ---------------------------------------------------------------------
describe("approval request", () => {
  it("offers no approval request without a selection", async () => {
    currentTenant = tenant(["content.create", "content.edit"]);
    renderIt(); // selected_variant null
    await screen.findByText("Primary");
    expect(screen.queryByRole("button", { name: /request approval/i })).not.toBeInTheDocument();
  });

  it("requests approval for the persisted selection sending no client action fields", async () => {
    currentTenant = tenant(["content.create"]);
    requestApprovalMock.mockResolvedValue(
      approval({ requested_by_user_id: "user-self" }),
    );
    renderIt(view({ selected_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.primary" } }));
    await userEvent.click(await screen.findByRole("button", { name: /request approval/i }));
    // Confirmation step before submitting.
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/records a decision only/i)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: /send request/i }));
    await waitFor(() => expect(requestApprovalMock).toHaveBeenCalledTimes(1));
    // Only the job id is passed — no actor/org/brand/fingerprint/variant from the client.
    expect(requestApprovalMock).toHaveBeenCalledWith("job-1");
    expect(await screen.findByText(/Waiting for review/i)).toBeInTheDocument();
  });

  it("handles a network failure without losing the creative", async () => {
    currentTenant = tenant(["content.create"]);
    requestApprovalMock.mockRejectedValue(new Error("network"));
    renderIt(view({ selected_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.primary" } }));
    await userEvent.click(await screen.findByRole("button", { name: /request approval/i }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /send request/i }));
    expect(await screen.findByText(/couldn't send the approval request/i)).toBeInTheDocument();
    expect(screen.getAllByText("Primary").length).toBeGreaterThan(0); // creative preserved
  });
});

// ---------------------------------------------------------------------
//  Reviewer experience
// ---------------------------------------------------------------------
describe("reviewer experience", () => {
  const selectedPrimary = { selected_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.primary" } };

  it("shows pending approval + approve/reject to a different authorized reviewer", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValue({ items: [approval()] });
    renderIt(view(selectedPrimary));
    expect(await screen.findByText(/Waiting for review/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^approve$/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^reject$/i })).toBeInTheDocument();
  });

  it("approves via the generic decision API and refreshes state", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValue({ items: [approval()] });
    approveMock.mockResolvedValue(approval({ status: "approved", decided_by_user_id: "user-reviewer" }));
    renderIt(view(selectedPrimary));
    await userEvent.click(await screen.findByRole("button", { name: /^approve$/i }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => expect(approveMock).toHaveBeenCalledWith("ap-1", undefined));
    expect(await screen.findByText(/^Approved$/i)).toBeInTheDocument();
    expect(executeMock).not.toHaveBeenCalled(); // never executes/publishes
  });

  it("rejects via the generic decision API", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValue({ items: [approval()] });
    rejectMock.mockResolvedValue(approval({ status: "rejected" }));
    renderIt(view(selectedPrimary));
    await userEvent.click(await screen.findByRole("button", { name: /^reject$/i }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /^reject$/i }));
    await waitFor(() => expect(rejectMock).toHaveBeenCalledWith("ap-1", undefined));
    expect(await screen.findByText(/Not approved/i)).toBeInTheDocument();
  });

  it("hides reviewer controls from the requester and explains another reviewer must decide", async () => {
    currentTenant = tenant(["settings.manage", "content.create"], "user-requester");
    listMock.mockResolvedValue({ items: [approval({ requested_by_user_id: "user-requester" })] });
    renderIt(view(selectedPrimary));
    expect(await screen.findByText(/different authorized reviewer must approve/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^approve$/i })).not.toBeInTheDocument();
  });

  it("hides reviewer controls from an unauthorized user", async () => {
    currentTenant = tenant(["content.edit"], "user-other"); // no settings.manage
    listMock.mockResolvedValue({ items: [approval()] });
    renderIt(view(selectedPrimary));
    expect(await screen.findByText(/Waiting for review/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^approve$/i })).not.toBeInTheDocument();
  });

  it("shows a safe message on a 403 self-approval rejection from the backend", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValue({ items: [approval()] });
    approveMock.mockRejectedValue(new ApiError("forbidden", 403, null));
    renderIt(view(selectedPrimary));
    await userEvent.click(await screen.findByRole("button", { name: /^approve$/i }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /^approve$/i }));
    expect(await screen.findByText(/can't approve your own request/i)).toBeInTheDocument();
  });

  it("re-reads authoritative state on a 409 decision conflict", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValueOnce({ items: [approval()] });
    approveMock.mockRejectedValue(new ApiError("conflict", 409, null));
    listMock.mockResolvedValueOnce({ items: [approval({ status: "rejected" })] });
    renderIt(view(selectedPrimary));
    await userEvent.click(await screen.findByRole("button", { name: /^approve$/i }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2)); // refetched authoritative state
    expect(await screen.findByText(/no longer matches|already decided/i)).toBeInTheDocument();
  });

  it("renders rejected and expired historical states without any execution control", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValue({ items: [approval({ status: "expired" })] });
    renderIt(view(selectedPrimary));
    expect(await screen.findByText("Expired")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^approve$/i })).not.toBeInTheDocument();
  });

  it("shows historical executed state and never renders an execute/publish control", async () => {
    currentTenant = tenant(["settings.manage"], "user-reviewer");
    listMock.mockResolvedValue({ items: [approval({ status: "executed", executed_at: "2026-02-01T00:00:00Z" })] });
    renderIt(view(selectedPrimary));
    expect(await screen.findByText(/Completed/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /execute|publish|launch/i })).not.toBeInTheDocument();
    expect(executeMock).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------
//  Stale approval
// ---------------------------------------------------------------------
describe("stale approval", () => {
  it("marks the old approval out-of-date when the selection changed, never as authorization for the new choice", async () => {
    currentTenant = tenant(["settings.manage", "content.create"], "user-reviewer");
    // Approval bound to output.primary, but the user now has output.cta_variants.0 selected.
    listMock.mockResolvedValue({ items: [approval({ arguments: { generation_job_id: "job-1", variant_key: "output.primary" } })] });
    renderIt(view({ selected_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.cta_variants.0" } }));
    expect(await screen.findByText(/Out of date/i)).toBeInTheDocument();
    expect(screen.getByText(/request approval again/i)).toBeInTheDocument();
    // The stale approval is NOT presented as a decision surface.
    expect(screen.queryByRole("button", { name: /^approve$/i })).not.toBeInTheDocument();
    // No automatic replacement proposal was created.
    expect(requestApprovalMock).not.toHaveBeenCalled();
  });

  it("offers a fresh approval request for the new selection without auto-creating one", async () => {
    currentTenant = tenant(["content.create"], "user-self");
    listMock.mockResolvedValue({ items: [approval({ arguments: { generation_job_id: "job-1", variant_key: "output.primary" } })] });
    renderIt(view({ selected_variant: { result_ref: { kind: "content", id: "a1" }, variant_key: "output.cta_variants.0" } }));
    expect(await screen.findByRole("button", { name: /request approval for this version/i })).toBeInTheDocument();
    expect(requestApprovalMock).not.toHaveBeenCalled();
  });
});
