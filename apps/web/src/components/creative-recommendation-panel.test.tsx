/**
 * P0-5D — Creative Result Experience tests.
 *
 * The panel surfaces the PERSISTED recommendation read-only. It must render each
 * availability state honestly, never fabricate missing fields, keep AI-recommended
 * and user-selected variants distinct, and turn an API error into a recoverable
 * recommendation-load error (never a generation failure).
 */

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  CreativeRecommendationReadResponse,
  CreativeRecommendationView,
} from "@/lib/api";

const getRecommendationMock = vi.fn();

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: { jobs: { getRecommendation: (id: string) => getRecommendationMock(id) } },
  };
});

import { CreativeRecommendationPanel } from "./creative-recommendation-panel";

const VIEW: CreativeRecommendationView = {
  id: "cr-1",
  generation_job_id: "job-1",
  result_ref: { kind: "content", id: "asset-1" },
  advisor_recommendation_id: "ar-1",
  verdict: "OK",
  recommendation: "Publish this post this week.",
  reason: "It aligns with your connected channel data.",
  next_action: null,
  confidence: 70,
  evidence: [{ key: "leads_7d", label: "Leads (7 days)", value: "5" }],
  confidence_reason: null,
  evidence_source: null,
  assumptions: [],
  limitations: [],
  expected_result: "May improve engagement for this objective.",
  business_impact_category: "lead",
  impact_metric: null,
  impact_horizon: null,
  impact_basis: null,
  recommended_variant: { result_ref: { kind: "content", id: "asset-1" }, variant_key: "output.primary" },
  selected_variant: null,
  alternatives: [],
  selectable_variants: [
    { variant_key: "output.primary", label: "Primary", preview: "Book now" },
    { variant_key: "output.variants.2", label: "Variant 3", preview: "Grab yours" },
  ],
  human_approval_required: true,
  approval_status: "not_required",
  approval_reference: null,
  status: "ready",
  version: 1,
  created_at: new Date().toISOString(),
  updated_at: new Date().toISOString(),
};

function env(
  state: CreativeRecommendationReadResponse["state"],
  recommendation: CreativeRecommendationView | null = null,
): CreativeRecommendationReadResponse {
  return { available: state === "available", state, recommendation };
}

afterEach(() => {
  getRecommendationMock.mockReset();
});

describe("CreativeRecommendationPanel", () => {
  it("renders nothing without a jobId (and never calls the API)", () => {
    const { container } = render(<CreativeRecommendationPanel jobId={null} />);
    expect(container).toBeEmptyDOMElement();
    expect(getRecommendationMock).not.toHaveBeenCalled();
  });

  it("renders the available recommendation with authoritative fields", async () => {
    getRecommendationMock.mockResolvedValue(env("available", VIEW));
    render(<CreativeRecommendationPanel jobId="job-1" />);
    expect(await screen.findByText("Publish this post this week.")).toBeInTheDocument();
    expect(screen.getByText("It aligns with your connected channel data.")).toBeInTheDocument();
    expect(screen.getByText("Leads")).toBeInTheDocument(); // impact label
    // Expected result = exact persisted qualitative text (no fabricated number).
    expect(screen.getByText("May improve engagement for this objective.")).toBeInTheDocument();
    // Evidence surfaced from authoritative data.
    expect(screen.getByText("Leads (7 days)")).toBeInTheDocument();
    expect(screen.getByText("5")).toBeInTheDocument();
    // Variant comparison renders from the authoritative selectable set (labels,
    // not raw keys); the AI pick is badged and no user selection is made yet.
    expect(screen.getByText("Primary")).toBeInTheDocument();
    expect(screen.getByText("Variant 3")).toBeInTheDocument();
    expect(screen.getByText("AI pick")).toBeInTheDocument();
    expect(screen.getByText(/haven't chosen a version yet/i)).toBeInTheDocument();
    // Approval is surfaced, and explicitly non-publishing.
    expect(screen.getByText(/Approval records a human decision/i)).toBeInTheDocument();
    expect(getRecommendationMock).toHaveBeenCalledWith("job-1");
  });

  it("shows confidence only when supplied; omits deferred/null fields", async () => {
    getRecommendationMock.mockResolvedValue(
      env("available", {
        ...VIEW,
        confidence: null,
        evidence: [],
        business_impact_category: null,
        recommended_variant: null,
        selected_variant: null,
        selectable_variants: [],
      }),
    );
    render(<CreativeRecommendationPanel jobId="job-1" />);
    await screen.findByText("Publish this post this week.");
    expect(screen.queryByText(/confidence/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Evidence we used")).not.toBeInTheDocument();
    expect(screen.queryByText("Business impact")).not.toBeInTheDocument();
    // No selectable variants → honest single-version copy, no comparison grid.
    expect(screen.queryByText("Primary")).not.toBeInTheDocument();
    expect(screen.getByText(/single version/i)).toBeInTheDocument();
  });

  it("keeps AI-recommended and user-selected variants distinct", async () => {
    getRecommendationMock.mockResolvedValue(
      env("available", {
        ...VIEW,
        selected_variant: { result_ref: { kind: "content", id: "asset-1" }, variant_key: "output.variants.2" },
      }),
    );
    render(<CreativeRecommendationPanel jobId="job-1" />);
    // AI pick (Primary) and the user's choice (Variant 3) are badged distinctly.
    await screen.findByText("AI pick");
    expect(screen.getByText("Your choice")).toBeInTheDocument();
    expect(screen.getByText("Primary")).toBeInTheDocument();
    expect(screen.getByText("Variant 3")).toBeInTheDocument();
    expect(screen.queryByText(/haven't chosen a version yet/i)).not.toBeInTheDocument();
  });

  it("explains a pending generation without showing a recommendation", async () => {
    getRecommendationMock.mockResolvedValue(env("generation_pending"));
    render(<CreativeRecommendationPanel jobId="job-1" />);
    expect(await screen.findByText(/still being prepared/i)).toBeInTheDocument();
    expect(screen.queryByText(/what we recommend/i)).not.toBeInTheDocument();
  });

  it("renders nothing for a failed generation (studio shows the failure)", async () => {
    getRecommendationMock.mockResolvedValue(env("generation_failed"));
    const { container } = render(<CreativeRecommendationPanel jobId="job-1" />);
    await waitFor(() => expect(getRecommendationMock).toHaveBeenCalled());
    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });

  it("explains a completed result with no recommendation (asset still usable)", async () => {
    getRecommendationMock.mockResolvedValue(env("not_generated"));
    render(<CreativeRecommendationPanel jobId="job-1" />);
    expect(await screen.findByText(/isn't available for this creative/i)).toBeInTheDocument();
    expect(screen.getByText(/still use, edit, and publish/i)).toBeInTheDocument();
  });

  it("shows a recoverable error (not a generation failure) and retries", async () => {
    getRecommendationMock.mockRejectedValueOnce(new Error("network")).mockResolvedValueOnce(env("available", VIEW));
    render(<CreativeRecommendationPanel jobId="job-1" />);
    expect(await screen.findByText(/couldn't load the AI recommendation/i)).toBeInTheDocument();
    expect(screen.getByText(/ready and unaffected/i)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByText("Publish this post this week.")).toBeInTheDocument();
  });

  it("uses the embedded snapshot as an initial value while fetching the authoritative read", async () => {
    // Delay the authoritative read so the initial snapshot is observably shown first.
    getRecommendationMock.mockImplementation(
      () =>
        new Promise((r) =>
          setTimeout(() => r(env("available", { ...VIEW, recommendation: "Authoritative text." })), 50),
        ),
    );
    render(<CreativeRecommendationPanel jobId="job-1" initial={VIEW} />);
    // Snapshot shows immediately (no loading flash)…
    expect(screen.getByText("Publish this post this week.")).toBeInTheDocument();
    // …then the authoritative read replaces it.
    expect(await screen.findByText("Authoritative text.")).toBeInTheDocument();
  });
});
