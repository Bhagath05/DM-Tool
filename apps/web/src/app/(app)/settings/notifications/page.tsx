"use client";

/**
 * Settings · Notifications (P0-6A.1).
 *
 * Wired to the REAL backend notification APIs — no localStorage, no invented
 * categories. Reads the authoritative catalog + preference matrix, the proactive
 * weekly-brief pause state, and the user's own delivery history; writes go
 * straight to the server and the UI re-syncs from the authoritative response.
 *
 * Honesty: channel availability comes from the catalog (email is live; slack/sms
 * show "coming soon"); locked cells (billing/security email) render disabled;
 * success/failure is shown explicitly and never claimed before the server
 * confirms; a load/save failure keeps the page usable and offers a retry.
 */

import {
  AlertCircle,
  Bell,
  CheckCircle2,
  type LucideIcon,
  Loader2,
  Mail,
  Megaphone,
  RefreshCw,
  ShieldCheck,
  Slack,
  Smartphone,
  TrendingUp,
  Wallet,
  Wand2,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { SectionHeading } from "@/components/ui/section-heading";
import { SkeletonCard } from "@/components/ui/skeleton";
import { StatusPill, type PillTone } from "@/components/ui/status-pill";
import {
  ApiError,
  api,
  type NotificationCatalog,
  type NotificationCategory,
  type NotificationChannel,
  type NotificationDeliveryStatus,
  type NotificationDeliveryView,
  type PreferenceCell,
  type PreferenceMatrix,
  type WeeklyBriefState,
} from "@/lib/api";
import { cn } from "@/lib/utils";

export const dynamic = "force-dynamic";

const CATEGORY_ICON: Record<string, LucideIcon> = {
  weekly_digest: Wand2,
  winner_alert: TrendingUp,
  campaign_alert: Megaphone,
  billing_alert: Wallet,
  security_alert: ShieldCheck,
  system_alert: Bell,
};
const CHANNEL_ICON: Record<NotificationChannel, LucideIcon> = {
  email: Mail,
  slack: Slack,
  sms: Smartphone,
};

type Loaded = {
  catalog: NotificationCatalog;
  matrix: PreferenceMatrix;
  brief: WeeklyBriefState;
  deliveries: NotificationDeliveryView[];
};
type State =
  | { kind: "loading" }
  | { kind: "error" }
  | { kind: "ready"; data: Loaded };

type Feedback = { tone: "good" | "bad"; msg: string } | null;

function cellFor(matrix: PreferenceMatrix, category: string, channel: string): PreferenceCell | undefined {
  return matrix.cells.find((c) => c.category === category && c.channel === channel);
}

export default function NotificationsSettingsPage() {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [feedback, setFeedback] = useState<Feedback>(null);
  const [savingKey, setSavingKey] = useState<string | null>(null); // "cat/chan" or "brief"

  const flash = useCallback((f: Feedback) => {
    setFeedback(f);
    if (f) window.setTimeout(() => setFeedback(null), 3500);
  }, []);

  const load = useCallback(async () => {
    setState({ kind: "loading" });
    try {
      const [catalog, matrix, brief, deliveries] = await Promise.all([
        api.notifications.catalog(),
        api.notifications.getPreferences(),
        api.notifications.weeklyBriefState(),
        api.notifications.deliveries(20),
      ]);
      setState({ kind: "ready", data: { catalog, matrix, brief, deliveries: deliveries.items } });
    } catch {
      setState({ kind: "error" });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  // --- mutations (authoritative: update state from the server response) ---
  const toggleCell = useCallback(
    async (category: NotificationCategory, channel: NotificationChannel, next: boolean) => {
      const key = `${category}/${channel}`;
      if (savingKey) return;
      setSavingKey(key);
      try {
        const matrix = await api.notifications.updatePreferences([{ category, channel, enabled: next }]);
        setState((s) => (s.kind === "ready" ? { kind: "ready", data: { ...s.data, matrix } } : s));
        flash({ tone: "good", msg: "Saved." });
      } catch (e) {
        const status = e instanceof ApiError ? e.status : 0;
        flash({
          tone: "bad",
          msg: status === 403 ? "You don't have permission to change this." : "Couldn't save — please try again.",
        });
      } finally {
        setSavingKey(null);
      }
    },
    [savingKey, flash],
  );

  const setBriefPaused = useCallback(
    async (paused: boolean) => {
      if (savingKey) return;
      setSavingKey("brief");
      try {
        const brief = paused
          ? await api.notifications.pauseWeeklyBrief()
          : await api.notifications.resumeWeeklyBrief();
        // Pause/resume rides the weekly_digest/email cell — re-read it too so the
        // matrix stays authoritative after this write.
        const matrix = await api.notifications.getPreferences();
        setState((s) => (s.kind === "ready" ? { kind: "ready", data: { ...s.data, brief, matrix } } : s));
        flash({ tone: "good", msg: paused ? "Weekly brief paused." : "Weekly brief resumed." });
      } catch {
        flash({ tone: "bad", msg: "Couldn't update the weekly brief — please try again." });
      } finally {
        setSavingKey(null);
      }
    },
    [savingKey, flash],
  );

  return (
    <div className="flex flex-col gap-8" data-testid="settings-notifications">
      <SectionHeading
        eyebrow="Settings · Notifications"
        heading="What we tell you, and where"
        description="Turn each category on or off, pause your weekly brief, and see exactly what we've sent you. Changes save to your account."
        size="lg"
      />

      {feedback && (
        <div
          role="status"
          data-testid="notifications-feedback"
          className={cn(
            "flex items-center gap-2 rounded-xl border px-4 py-3 text-sm",
            feedback.tone === "good"
              ? "border-good-border bg-good-soft text-good-soft-foreground"
              : "border-bad-border bg-bad-soft text-bad-soft-foreground",
          )}
        >
          {feedback.tone === "good" ? (
            <CheckCircle2 className="h-4 w-4 shrink-0" aria-hidden />
          ) : (
            <AlertCircle className="h-4 w-4 shrink-0" aria-hidden />
          )}
          {feedback.msg}
        </div>
      )}

      {state.kind === "loading" && (
        <div className="flex flex-col gap-4" data-testid="notifications-loading" aria-busy="true">
          <SkeletonCard />
          <SkeletonCard />
        </div>
      )}

      {state.kind === "error" && (
        <div
          data-testid="notifications-error"
          className="flex flex-col gap-3 rounded-xl border border-border bg-card p-6 text-sm sm:flex-row sm:items-center sm:justify-between"
        >
          <span className="flex items-start gap-2 text-muted-foreground">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-watch" aria-hidden />
            We couldn&apos;t load your notification settings right now.
          </span>
          <Button variant="outline" size="sm" onClick={() => void load()}>
            <RefreshCw className="h-3.5 w-3.5" aria-hidden /> Try again
          </Button>
        </div>
      )}

      {state.kind === "ready" && (
        <ReadyView
          data={state.data}
          savingKey={savingKey}
          onToggleCell={toggleCell}
          onSetBriefPaused={setBriefPaused}
        />
      )}
    </div>
  );
}

function ReadyView({
  data,
  savingKey,
  onToggleCell,
  onSetBriefPaused,
}: {
  data: Loaded;
  savingKey: string | null;
  onToggleCell: (c: NotificationCategory, ch: NotificationChannel, next: boolean) => void;
  onSetBriefPaused: (paused: boolean) => void;
}) {
  const { catalog, matrix, brief, deliveries } = data;
  const emailLive = catalog.channels.find((c) => c.id === "email")?.delivery_status === "available";
  // The weekly brief has its own card; every OTHER category shows an email toggle.
  const otherCategories = catalog.categories.filter((c) => c.id !== "weekly_digest");

  return (
    <>
      {/* Proactive weekly brief */}
      <section className="card-surface flex flex-col gap-4 p-6" data-testid="notifications-weekly-brief">
        <div className="flex items-start justify-between gap-4">
          <div className="flex max-w-prose flex-col gap-1">
            <div className="flex items-center gap-2">
              <Wand2 className="h-4 w-4 text-ai" aria-hidden />
              <h4 className="text-card-title font-semibold">Weekly AI Coach brief</h4>
              <StatusPill tone={brief.paused ? "muted" : "good"} size="sm" dot>
                {brief.paused ? "Paused" : "On"}
              </StatusPill>
            </div>
            <p className="text-sm text-muted-foreground">
              What&apos;s working, what to do next, and the week&apos;s expected impact — emailed to
              your account every Monday morning. Advice only; nothing is published or spent.
            </p>
          </div>
          <Button
            variant={brief.paused ? "default" : "outline"}
            size="sm"
            disabled={savingKey === "brief"}
            onClick={() => onSetBriefPaused(!brief.paused)}
            data-testid="weekly-brief-toggle"
          >
            {savingKey === "brief" && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />}
            {brief.paused ? "Resume" : "Pause"}
          </Button>
        </div>
      </section>

      {/* Channels */}
      <section className="flex flex-col gap-4" data-testid="notifications-channels">
        <SectionHeading eyebrow="Channels" heading="Where alerts land" />
        <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
          {catalog.channels.map((ch) => {
            const Icon = CHANNEL_ICON[ch.id];
            const live = ch.delivery_status === "available";
            const tone: PillTone = live ? "good" : "muted";
            return (
              <article
                key={ch.id}
                data-testid={`channel-${ch.id}`}
                className="card-surface flex flex-col gap-3 p-5"
              >
                <header className="flex items-center gap-3">
                  <span className="flex h-9 w-9 items-center justify-center rounded-lg border border-border bg-muted text-foreground/80">
                    <Icon className="h-4 w-4" aria-hidden />
                  </span>
                  <div className="flex flex-col">
                    <span className="text-sm font-semibold text-foreground">{ch.display_name}</span>
                    <StatusPill tone={tone} size="sm" dot>
                      {live ? "Active" : "Coming soon"}
                    </StatusPill>
                  </div>
                </header>
                <p className="text-xs text-muted-foreground">
                  {live ? ch.description : ch.pending_reason ?? "Coming soon."}
                </p>
              </article>
            );
          })}
        </div>
      </section>

      {/* Categories (email) */}
      <section className="flex flex-col gap-4" data-testid="notifications-categories">
        <SectionHeading
          eyebrow="What to send"
          heading="Email notifications"
          description="Choose which emails we send. Billing and security notices stay on for your protection."
        />
        <ul className="card-surface flex flex-col divide-y divide-border/60 p-0">
          {otherCategories.map((cat) => {
            const cell = cellFor(matrix, cat.id, "email");
            const enabled = cell?.enabled ?? cat.default_channels.includes("email");
            const locked = cell?.locked ?? cat.locked_channels.includes("email");
            const Icon = CATEGORY_ICON[cat.id] ?? Bell;
            const key = `${cat.id}/email`;
            return (
              <li
                key={cat.id}
                data-testid={`notification-category-${cat.id}`}
                className="flex items-start gap-4 px-6 py-4"
              >
                <span className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-border bg-muted text-foreground/80">
                  <Icon className="h-4 w-4" aria-hidden />
                </span>
                <div className="flex min-w-0 flex-1 flex-col gap-1">
                  <div className="flex items-center justify-between gap-3">
                    <h5 className="text-sm font-semibold text-foreground">{cat.display_name}</h5>
                    <Toggle
                      checked={enabled}
                      disabled={locked || savingKey === key || !emailLive}
                      saving={savingKey === key}
                      onChange={() => onToggleCell(cat.id, "email", !enabled)}
                      label={`${enabled ? "Disable" : "Enable"} ${cat.display_name} email`}
                      testId={`toggle-${cat.id}`}
                    />
                  </div>
                  <p className="text-sm leading-relaxed text-muted-foreground">{cat.description}</p>
                  {locked && (
                    <p className="text-xs text-muted-foreground/80">
                      Always on — can&apos;t be turned off.
                    </p>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      </section>

      {/* Delivery history */}
      <section className="flex flex-col gap-4" data-testid="notifications-history">
        <SectionHeading
          eyebrow="Delivery history"
          heading="What we've sent you"
          description="The most recent notifications we tried to deliver, and what happened."
        />
        {deliveries.length === 0 ? (
          <div className="card-surface flex items-center gap-2 p-6 text-sm text-muted-foreground">
            <Bell className="h-4 w-4 shrink-0" aria-hidden />
            Nothing delivered yet. Your weekly brief and alerts will appear here once they&apos;re sent.
          </div>
        ) : (
          <ul className="card-surface flex flex-col divide-y divide-border/60 p-0">
            {deliveries.map((d) => (
              <li key={d.id} className="flex items-center justify-between gap-4 px-6 py-3" data-testid="delivery-row">
                <div className="flex min-w-0 flex-col">
                  <span className="truncate text-sm font-medium text-foreground">
                    {d.subject ?? d.category}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {d.channel} · {new Date(d.created_at).toLocaleDateString()}
                  </span>
                </div>
                <DeliveryStatusPill status={d.status} />
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}

const DELIVERY_TONE: Record<NotificationDeliveryStatus, { tone: PillTone; label: string }> = {
  sent: { tone: "good", label: "Sent" },
  queued: { tone: "watch", label: "Sending" },
  failed: { tone: "bad", label: "Failed" },
  suppressed: { tone: "bad", label: "Blocked" },
  skipped: { tone: "muted", label: "Skipped" },
};

function DeliveryStatusPill({ status }: { status: NotificationDeliveryStatus }) {
  const s = DELIVERY_TONE[status];
  return (
    <StatusPill tone={s.tone} size="sm">
      {s.label}
    </StatusPill>
  );
}

function Toggle({
  checked,
  disabled,
  saving,
  onChange,
  label,
  testId,
}: {
  checked: boolean;
  disabled?: boolean;
  saving?: boolean;
  onChange: () => void;
  label: string;
  testId?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={onChange}
      data-testid={testId}
      className={cn(
        "relative inline-flex h-6 w-11 shrink-0 rounded-full border transition-colors duration-200",
        checked ? "border-ai bg-ai" : "border-border bg-muted",
        disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer",
      )}
    >
      <span
        aria-hidden
        className={cn(
          "pointer-events-none absolute top-0.5 flex h-4 w-4 items-center justify-center rounded-full bg-white shadow-sm transition-transform duration-200",
          checked ? "translate-x-[22px]" : "translate-x-0.5",
        )}
      >
        {saving && <Loader2 className="h-3 w-3 animate-spin text-ai" aria-hidden />}
      </span>
    </button>
  );
}
