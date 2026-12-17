/**
 * P0-6A.1 — Settings · Notifications page (real-API integration).
 *
 * Pins that the page reads the authoritative catalog/matrix/brief/history, writes
 * through the real endpoints, re-syncs from the server response, surfaces
 * success/failure, keeps billing/security locked, and handles load failure.
 */

import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  NotificationCatalog,
  PreferenceMatrix,
  NotificationDeliveryList,
  WeeklyBriefState,
} from "@/lib/api";

const catalogMock = vi.fn();
const getPreferencesMock = vi.fn();
const updatePreferencesMock = vi.fn();
const deliveriesMock = vi.fn();
const weeklyBriefStateMock = vi.fn();
const pauseMock = vi.fn();
const resumeMock = vi.fn();

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual, // keep ApiError
    api: {
      notifications: {
        catalog: () => catalogMock(),
        getPreferences: () => getPreferencesMock(),
        updatePreferences: (u: unknown) => updatePreferencesMock(u),
        deliveries: (n?: number) => deliveriesMock(n),
        weeklyBriefState: () => weeklyBriefStateMock(),
        pauseWeeklyBrief: () => pauseMock(),
        resumeWeeklyBrief: () => resumeMock(),
      },
    },
  };
});

import { ApiError } from "@/lib/api";

import NotificationsSettingsPage from "./page";

const CATALOG: NotificationCatalog = {
  categories: [
    { id: "weekly_digest", display_name: "Weekly digest", description: "Mondays.", default_channels: ["email"], locked_channels: [] },
    { id: "winner_alert", display_name: "New winner detected", description: "A creative is winning.", default_channels: ["email"], locked_channels: [] },
    { id: "billing_alert", display_name: "Billing & plan updates", description: "Invoices.", default_channels: ["email"], locked_channels: ["email"] },
  ],
  channels: [
    { id: "email", display_name: "Email", description: "To your account email.", delivery_status: "available", pending_reason: null },
    { id: "slack", display_name: "Slack", description: "Slack.", delivery_status: "placeholder", pending_reason: "Slack arrives later." },
    { id: "sms", display_name: "SMS", description: "SMS.", delivery_status: "placeholder", pending_reason: "SMS arrives later." },
  ],
};

function matrix(winnerEnabled = true): PreferenceMatrix {
  return {
    cells: [
      { category: "weekly_digest", channel: "email", enabled: true, source: "system", locked: false, updated_at: null },
      { category: "winner_alert", channel: "email", enabled: winnerEnabled, source: "user", locked: false, updated_at: null },
      { category: "billing_alert", channel: "email", enabled: true, source: "system", locked: true, updated_at: null },
    ],
  };
}

const BRIEF: WeeklyBriefState = { paused: false };
const DELIVERIES: NotificationDeliveryList = {
  items: [
    { id: "d1", category: "weekly_digest", channel: "email", status: "sent", recipient: "me@x.co", subject: "Your weekly brief", attempts: 1, created_at: "2026-12-14T08:00:00Z", sent_at: "2026-12-14T08:00:01Z" },
    { id: "d2", category: "weekly_digest", channel: "email", status: "skipped", recipient: null, subject: null, attempts: 0, created_at: "2026-12-07T08:00:00Z", sent_at: null },
  ],
};

function primeHappyPath() {
  catalogMock.mockResolvedValue(CATALOG);
  getPreferencesMock.mockResolvedValue(matrix());
  weeklyBriefStateMock.mockResolvedValue(BRIEF);
  deliveriesMock.mockResolvedValue(DELIVERIES);
}

afterEach(() => {
  vi.clearAllMocks();
});

describe("NotificationsSettingsPage", () => {
  it("renders real catalog categories + channels + history from the API", async () => {
    primeHappyPath();
    render(<NotificationsSettingsPage />);
    expect(await screen.findByText("New winner detected")).toBeInTheDocument();
    expect(screen.getByText("Billing & plan updates")).toBeInTheDocument();
    // Email channel is live, slack/sms coming soon (from catalog delivery_status).
    expect(within(screen.getByTestId("channel-email")).getByText("Active")).toBeInTheDocument();
    expect(within(screen.getByTestId("channel-slack")).getByText("Coming soon")).toBeInTheDocument();
    // Delivery history rows render with status.
    expect(screen.getByText("Your weekly brief")).toBeInTheDocument();
    expect(screen.getAllByTestId("delivery-row")).toHaveLength(2);
  });

  it("persists a category toggle via the real endpoint and re-syncs from the response", async () => {
    primeHappyPath();
    updatePreferencesMock.mockResolvedValue(matrix(false));
    render(<NotificationsSettingsPage />);
    const toggle = await screen.findByTestId("toggle-winner_alert");
    expect(toggle).toHaveAttribute("aria-checked", "true");
    await userEvent.click(toggle);
    await waitFor(() =>
      expect(updatePreferencesMock).toHaveBeenCalledWith([
        { category: "winner_alert", channel: "email", enabled: false },
      ]),
    );
    expect(await screen.findByTestId("notifications-feedback")).toHaveTextContent(/saved/i);
    await waitFor(() => expect(screen.getByTestId("toggle-winner_alert")).toHaveAttribute("aria-checked", "false"));
  });

  it("keeps billing locked (disabled toggle, cannot be turned off)", async () => {
    primeHappyPath();
    render(<NotificationsSettingsPage />);
    const locked = await screen.findByTestId("toggle-billing_alert");
    expect(locked).toBeDisabled();
    expect(locked).toHaveAttribute("aria-checked", "true");
  });

  it("does not render a weekly_digest row (it has its own brief card)", async () => {
    primeHappyPath();
    render(<NotificationsSettingsPage />);
    await screen.findByText("New winner detected");
    expect(screen.queryByTestId("notification-category-weekly_digest")).not.toBeInTheDocument();
    expect(screen.getByTestId("notifications-weekly-brief")).toBeInTheDocument();
  });

  it("pauses the weekly brief via the real endpoint", async () => {
    primeHappyPath();
    pauseMock.mockResolvedValue({ paused: true });
    getPreferencesMock.mockResolvedValue(matrix()); // re-read after the write
    render(<NotificationsSettingsPage />);
    const btn = await screen.findByTestId("weekly-brief-toggle");
    expect(btn).toHaveTextContent(/pause/i);
    await userEvent.click(btn);
    await waitFor(() => expect(pauseMock).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/weekly brief paused/i)).toBeInTheDocument();
    expect(await screen.findByTestId("weekly-brief-toggle")).toHaveTextContent(/resume/i);
  });

  it("surfaces a save failure without claiming success", async () => {
    primeHappyPath();
    updatePreferencesMock.mockRejectedValue(new ApiError("forbidden", 403, null));
    render(<NotificationsSettingsPage />);
    await userEvent.click(await screen.findByTestId("toggle-winner_alert"));
    expect(await screen.findByTestId("notifications-feedback")).toHaveTextContent(/permission/i);
    // State unchanged (still enabled) — never claimed success.
    expect(screen.getByTestId("toggle-winner_alert")).toHaveAttribute("aria-checked", "true");
  });

  it("shows a recoverable error when loading fails, then retries", async () => {
    catalogMock.mockRejectedValueOnce(new Error("network"));
    getPreferencesMock.mockResolvedValue(matrix());
    weeklyBriefStateMock.mockResolvedValue(BRIEF);
    deliveriesMock.mockResolvedValue(DELIVERIES);
    render(<NotificationsSettingsPage />);
    expect(await screen.findByTestId("notifications-error")).toBeInTheDocument();
    catalogMock.mockResolvedValue(CATALOG);
    await userEvent.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByText("New winner detected")).toBeInTheDocument();
  });
});
