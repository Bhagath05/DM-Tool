"use client";

import {
  AlertCircle,
  Clock,
  Info,
  Loader2,
  RefreshCw,
  Sparkles,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { CreativeVariantApproval } from "@/components/creative-variant-approval";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ConfidenceBar } from "@/components/ui/confidence-bar";
import {
  api,
  type CreativeRecommendationReadResponse,
  type CreativeRecommendationView,
} from "@/lib/api";
import { cn } from "@/lib/utils";

/**
 * P0-5D — Creative Result Experience.
 *
 * Read-only panel that surfaces the PERSISTED AI recommendation for a generated
 * asset (from the authoritative GET /jobs/{id}/recommendation). It explains, in
 * plain English, what the AI recommends, why, the supporting evidence, the
 * recommended variant, and whether the user has selected a different one.
 *
 * It NEVER fabricates: null/deferred fields are omitted or shown as an honest
 * absence. It NEVER writes (no selection/approval/publish controls here — those
 * are P0-5E). A recommendation API error never looks like a generation failure.
 */

const IMPACT_LABEL: Record<string, string> = {
  revenue: "Revenue",
  lead: "Leads",
  customer: "Customers",
  time: "Time saved",
  cost: "Cost",
};

type PanelState =
  | { kind: "loading" }
  | { kind: "ready"; env: CreativeRecommendationReadResponse }
  | { kind: "error"; message: string };

export function CreativeRecommendationPanel({
  jobId,
  initial,
  className,
}: {
  jobId: string | null | undefined;
  /** Optional embedded snapshot used as an initial convenience only — the
   *  dedicated endpoint fetched below is authoritative. */
  initial?: CreativeRecommendationView | null;
  className?: string;
}) {
  const [state, setState] = useState<PanelState>(
    initial
      ? { kind: "ready", env: { available: true, state: "available", recommendation: initial } }
      : { kind: "loading" },
  );

  const load = useCallback(async () => {
    if (!jobId) return;
    // Do NOT flash loading here: the initial useState shows a skeleton on first
    // mount (no snapshot), and a refetch/retry keeps the current view until it
    // resolves — so an embedded snapshot is never clobbered.
    try {
      const env = await api.jobs.getRecommendation(jobId);
      setState({ kind: "ready", env });
    } catch {
      // Never surface raw exception strings; a recommendation read error is
      // recoverable and must not look like a generation failure.
      setState({
        kind: "error",
        message: "We couldn't load the AI recommendation right now.",
      });
    }
  }, [jobId]);

  useEffect(() => {
    if (jobId) void load();
  }, [jobId, load]);

  if (!jobId) return null;

  if (state.kind === "loading") {
    return (
      <Card className={className} aria-busy="true">
        <CardContent className="flex items-center gap-2 py-6 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
          Preparing your AI recommendation…
        </CardContent>
      </Card>
    );
  }

  if (state.kind === "error") {
    // A recommendation read error must NOT look like a generation failure —
    // the asset itself is unaffected. Offer a safe, recoverable retry.
    return (
      <Card className={className}>
        <CardContent className="flex flex-col gap-3 py-5 text-sm sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-start gap-2 text-muted-foreground">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-watch" aria-hidden />
            <span>{state.message} Your creative is ready and unaffected.</span>
          </div>
          <button
            type="button"
            onClick={() => void load()}
            className="inline-flex items-center gap-1.5 self-start rounded-md border px-2.5 py-1.5 text-xs font-medium hover:bg-muted sm:self-auto"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden />
            Try again
          </button>
        </CardContent>
      </Card>
    );
  }

  const { env } = state;

  // generation_failed: the studio already shows the failure experience — never
  // present a recommendation as if generation succeeded.
  if (env.state === "generation_failed") return null;

  if (env.state === "generation_pending") {
    return (
      <Card className={className}>
        <CardContent className="flex items-center gap-2 py-6 text-sm text-muted-foreground">
          <Clock className="h-4 w-4 shrink-0" aria-hidden />
          Your creative is still being prepared. The AI recommendation will appear
          once it&apos;s ready.
        </CardContent>
      </Card>
    );
  }

  if (env.state === "not_generated" || !env.recommendation) {
    // Completed, but no recommendation was persisted. The asset stays usable;
    // do NOT imply generation failed, and do NOT claim evidence was evaluated.
    return (
      <Card className={className}>
        <CardContent className="flex items-start gap-2 py-5 text-sm text-muted-foreground">
          <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
          <span>
            An AI recommendation isn&apos;t available for this creative. You can
            still use, edit, and publish it as normal.
          </span>
        </CardContent>
      </Card>
    );
  }

  return (
    <AvailableRecommendation
      rec={env.recommendation}
      jobId={jobId}
      onChanged={load}
      className={className}
    />
  );
}

function AvailableRecommendation({
  rec,
  jobId,
  onChanged,
  className,
}: {
  rec: CreativeRecommendationView;
  jobId: string;
  onChanged: () => Promise<void> | void;
  className?: string;
}) {
  const impact = rec.business_impact_category
    ? IMPACT_LABEL[rec.business_impact_category] ?? rec.business_impact_category
    : null;

  return (
    <Card className={className} aria-labelledby="ai-rec-title">
      <CardHeader className="flex flex-row items-start justify-between gap-3">
        <CardTitle id="ai-rec-title" className="flex items-center gap-2 text-base">
          <Sparkles className="h-4 w-4 text-ai" aria-hidden />
          What we recommend
        </CardTitle>
        {typeof rec.confidence === "number" && (
          <ConfidenceBar value={rec.confidence} size="sm" className="w-32" />
        )}
      </CardHeader>
      <CardContent className="space-y-4 text-sm">
        {rec.recommendation && (
          <p className="font-medium text-foreground">{rec.recommendation}</p>
        )}

        {rec.reason && (
          <Field label="Why">
            <p>{rec.reason}</p>
          </Field>
        )}

        {impact && (
          <Field label="Business impact">
            <span className="inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-xs font-medium">
              {impact}
            </span>
          </Field>
        )}

        {rec.expected_result && (
          <Field label="What to expect">
            {/* Exact persisted qualitative text — never a fabricated number. */}
            <p>{rec.expected_result}</p>
          </Field>
        )}

        {rec.evidence.length > 0 && (
          <Field label="Evidence we used">
            <ul className="space-y-1">
              {rec.evidence.map((e) => (
                <li key={e.key} className="flex items-center justify-between gap-2">
                  <span className="text-muted-foreground">{e.label}</span>
                  <span className="font-medium">{e.value}</span>
                </li>
              ))}
            </ul>
          </Field>
        )}

        {/* P0-5E.4 — variant comparison + selection + human approval. Reads the
         *  authoritative selectable set; never publishes/executes. */}
        <CreativeVariantApproval
          recommendation={rec}
          jobId={jobId}
          onRecommendationChange={onChanged}
        />
      </CardContent>
    </Card>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
        {label}
      </div>
      <div className={cn("mt-1")}>{children}</div>
    </div>
  );
}
