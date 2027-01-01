"use client";

/**
 * P0-5E.4 — Creative variant comparison + selection + human-approval experience.
 *
 * Extends the P0-5D result experience with the interactive workflow:
 *   compare the real server-enumerated variants → select one → request human
 *   approval for the persisted selection → (a different authorized reviewer)
 *   approve/reject → see the recorded decision.
 *
 * Authoritative backend state only — never optimistic. The full selectable set
 * comes from `recommendation.selectable_variants` (P0-5E.4A); the frontend never
 * constructs keys, infers variants, or fabricates previews. Approval reuses the
 * generic `agent_action_approvals` API; there is NO publish/execute control here
 * (approval records a decision; it never publishes).
 *
 * Without a tenant context (e.g. in isolation) this renders read-only: the
 * comparison is shown, but no selection/approval calls are made.
 */

import { AlertCircle, Check, Loader2, ShieldCheck, Sparkles } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";

import { useTenantOptional } from "@/components/tenant-provider";
import { Button } from "@/components/ui/button";
import { Modal } from "@/components/ui/modal";
import { StatusPill, type PillTone } from "@/components/ui/status-pill";
import { Textarea } from "@/components/ui/textarea";
import {
  ApiError,
  api,
  type ApprovalView,
  type CreativeRecommendationView,
  type SelectableVariantView,
} from "@/lib/api";
import { cn } from "@/lib/utils";

const CREATIVE_TOOL = "publish_creative_variant";

const APPROVAL_UI: Record<
  string,
  { tone: PillTone; label: string; desc: string }
> = {
  pending: {
    tone: "watch",
    label: "Waiting for review",
    desc: "Waiting for an authorized reviewer to approve or reject this.",
  },
  approved: {
    tone: "good",
    label: "Approved",
    desc: "A reviewer approved this. Nothing has been published — approval only records the decision.",
  },
  rejected: {
    tone: "bad",
    label: "Not approved",
    desc: "A reviewer decided not to approve this.",
  },
  expired: {
    tone: "muted",
    label: "Expired",
    desc: "This request expired. Request approval again if you still want it reviewed.",
  },
  executed: {
    tone: "neutral",
    label: "Completed",
    desc: "This action was carried out earlier.",
  },
  failed: {
    tone: "bad",
    label: "Didn't complete",
    desc: "A later step did not complete.",
  },
};

function argString(args: Record<string, unknown> | undefined, key: string): string | null {
  const v = args?.[key];
  return typeof v === "string" ? v : null;
}

/** The most recent creative-variant approval for THIS job (tenant-scoped by the
 *  server). Matched by the consequential tool + the server-recorded job id — the
 *  frontend never trusts a client-constructed identity. */
function pickCurrentApproval(items: ApprovalView[], jobId: string): ApprovalView | null {
  const mine = items
    .filter(
      (a) => a.tool_name === CREATIVE_TOOL && argString(a.arguments, "generation_job_id") === jobId,
    )
    .sort((a, b) => (a.created_at < b.created_at ? 1 : -1));
  return mine[0] ?? null;
}

type ConfirmKind = "request" | "approve" | "reject";

export function CreativeVariantApproval({
  recommendation,
  jobId,
  onRecommendationChange,
}: {
  recommendation: CreativeRecommendationView;
  jobId: string;
  onRecommendationChange: () => Promise<void> | void;
}) {
  const tenant = useTenantOptional();
  const interactive = tenant !== null;
  const canEdit = tenant?.can("content.edit") ?? false;
  const canRequest = tenant?.can("content.create") ?? false;
  const canReview = tenant?.can("settings.manage") ?? false;
  const userId = tenant?.user?.id ?? null;

  const variants: SelectableVariantView[] = useMemo(
    () => recommendation.selectable_variants ?? [],
    [recommendation.selectable_variants],
  );
  const recommendedKey = recommendation.recommended_variant?.variant_key ?? null;
  const selectedKey = recommendation.selected_variant?.variant_key ?? null;

  const [saving, setSaving] = useState<string | null>(null);
  const [selError, setSelError] = useState<string | null>(null);
  const [approval, setApproval] = useState<ApprovalView | null>(null);
  const [approvalLoaded, setApprovalLoaded] = useState(false);
  const [busy, setBusy] = useState<ConfirmKind | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<ConfirmKind | null>(null);
  const [reason, setReason] = useState("");
  const [announce, setAnnounce] = useState("");

  const labelFor = useCallback(
    (key: string | null) => (key ? variants.find((v) => v.variant_key === key)?.label ?? key : null),
    [variants],
  );

  const loadApproval = useCallback(async () => {
    if (!interactive || !recommendation.human_approval_required) {
      setApprovalLoaded(true);
      return;
    }
    try {
      const res = await api.agentActions.list();
      setApproval(pickCurrentApproval(res.items, jobId));
    } catch {
      // Non-fatal — the approval surface is secondary; keep the creative +
      // comparison usable even if this read fails.
      setApproval(null);
    } finally {
      setApprovalLoaded(true);
    }
  }, [interactive, recommendation.human_approval_required, jobId]);

  useEffect(() => {
    void loadApproval();
  }, [loadApproval]);

  const onSelect = useCallback(
    async (key: string) => {
      if (!interactive || !canEdit || saving) return;
      if (key === selectedKey) return;
      setSaving(key);
      setSelError(null);
      try {
        await api.jobs.selectVariant(jobId, key);
        await onRecommendationChange(); // authoritative refetch — never optimistic
        await loadApproval(); // selection may make an existing approval stale
        setAnnounce(`Selected ${labelFor(key)}.`);
      } catch (e) {
        const status = e instanceof ApiError ? e.status : 0;
        setSelError(
          status === 403
            ? "You don't have permission to choose a version."
            : status === 422
              ? "That version isn't available for this creative."
              : "We couldn't save your choice. Your creative is unchanged — please try again.",
        );
      } finally {
        setSaving(null);
      }
    },
    [interactive, canEdit, saving, selectedKey, jobId, onRecommendationChange, loadApproval, labelFor],
  );

  const doRequest = useCallback(async () => {
    setBusy("request");
    setActionError(null);
    try {
      const row = await api.jobs.requestApproval(jobId);
      setApproval(row);
      setConfirm(null);
      setAnnounce("Approval requested. An authorized reviewer will decide.");
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      setActionError(
        status === 403
          ? "You don't have permission to request approval."
          : status === 409
            ? "There's already an active request for this selection."
            : "We couldn't send the approval request. Please try again.",
      );
      if (status === 409) await loadApproval();
      if (status === 409) setConfirm(null);
    } finally {
      setBusy(null);
    }
  }, [jobId, loadApproval]);

  const doDecide = useCallback(
    async (kind: "approve" | "reject") => {
      if (!approval) return;
      setBusy(kind);
      setActionError(null);
      try {
        const row =
          kind === "approve"
            ? await api.agentActions.approve(approval.id, reason || undefined)
            : await api.agentActions.reject(approval.id, reason || undefined);
        setApproval(row);
        setConfirm(null);
        setReason("");
        setAnnounce(kind === "approve" ? "Request approved." : "Request rejected.");
      } catch (e) {
        const status = e instanceof ApiError ? e.status : 0;
        setActionError(
          status === 403
            ? "You can't approve your own request — another authorized reviewer must decide."
            : status === 404
              ? "This request no longer exists. Refreshing…"
              : status === 409
                ? "This no longer matches the current selection, or was already decided. A new approval request is needed."
                : "We couldn't record the decision. Please try again.",
        );
        if (status === 404 || status === 409) {
          await loadApproval();
          setConfirm(null);
        }
      } finally {
        setBusy(null);
      }
    },
    [approval, reason, loadApproval],
  );

  const status = approval?.status ?? null;
  const approvalVariantKey = argString(approval?.arguments, "variant_key");
  const isPending = status === "pending";
  const isStale = isPending && approvalVariantKey !== null && approvalVariantKey !== selectedKey;
  const isRequester =
    approval !== null && userId !== null && approval.requested_by_user_id === userId;
  const canShowRequest =
    interactive && canRequest && selectedKey !== null && (!approval || !isPending || isStale);
  const canShowReviewer = interactive && canReview && isPending && !isStale && !isRequester;

  return (
    <section aria-labelledby="cv-variants-title" className="space-y-3">
      <div aria-live="polite" className="sr-only">
        {announce}
      </div>

      <h3
        id="cv-variants-title"
        className="text-xs font-medium uppercase tracking-wide text-muted-foreground"
      >
        {variants.length > 0 ? "Choose your version" : "Version"}
      </h3>

      {variants.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          This creative has a single version — there are no alternatives to choose from.
        </p>
      ) : (
        <ul
          role={interactive && canEdit ? "radiogroup" : "list"}
          aria-label="Creative versions"
          className="grid gap-2 sm:grid-cols-2"
        >
          {variants.map((v) => (
            <VariantCard
              key={v.variant_key}
              variant={v}
              recommended={v.variant_key === recommendedKey}
              selected={v.variant_key === selectedKey}
              interactive={interactive && canEdit}
              saving={saving === v.variant_key}
              anySaving={saving !== null}
              onSelect={() => onSelect(v.variant_key)}
            />
          ))}
        </ul>
      )}

      {selError && <RecoverableError msg={selError} />}

      {variants.length > 0 && selectedKey === null && (
        <p className="text-xs text-muted-foreground">
          You haven&apos;t chosen a version yet
          {recommendedKey ? " — the AI-recommended one is marked." : "."}
        </p>
      )}

      {recommendation.human_approval_required && (approvalLoaded || !interactive) && (
        <div className="space-y-2 rounded-md border bg-muted/30 p-3">
          <div className="flex flex-wrap items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-muted-foreground" aria-hidden />
            <span className="text-sm font-medium">Human approval</span>
            {isStale ? (
              <StatusPill tone="watch" size="sm">
                Out of date
              </StatusPill>
            ) : (
              approval &&
              APPROVAL_UI[approval.status] && (
                <StatusPill tone={APPROVAL_UI[approval.status].tone} size="sm">
                  {APPROVAL_UI[approval.status].label}
                </StatusPill>
              )
            )}
          </div>

          {isStale ? (
            <p className="text-sm text-muted-foreground">
              The earlier request was for a different version than the one you&apos;ve selected now.
              It can&apos;t approve your current choice — request approval again.
            </p>
          ) : approval ? (
            <p className="text-sm text-muted-foreground">
              {APPROVAL_UI[approval.status]?.desc}
              {approvalVariantKey && (
                <span className="mt-1 block text-xs">For: {labelFor(approvalVariantKey)}</span>
              )}
            </p>
          ) : (
            <p className="text-sm text-muted-foreground">
              Approval records a human decision. It does <strong>not</strong> publish, launch, or
              send anything.
            </p>
          )}

          {isPending && !isStale && isRequester && (
            <p className="text-xs text-muted-foreground">
              You requested this. A different authorized reviewer must approve or reject it.
            </p>
          )}

          {actionError && <RecoverableError msg={actionError} />}

          {(canShowRequest || canShowReviewer) && (
            <div className="flex flex-wrap gap-2 pt-0.5">
              {canShowRequest && (
                <Button size="sm" disabled={busy !== null} onClick={() => setConfirm("request")}>
                  {isStale ? "Request approval for this version" : "Request approval"}
                </Button>
              )}
              {canShowReviewer && (
                <>
                  <Button size="sm" disabled={busy !== null} onClick={() => setConfirm("approve")}>
                    Approve
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy !== null}
                    onClick={() => setConfirm("reject")}
                  >
                    Reject
                  </Button>
                </>
              )}
            </div>
          )}
        </div>
      )}

      <Modal
        open={confirm !== null}
        onOpenChange={(o) => {
          if (!o && busy === null) {
            setConfirm(null);
            setReason("");
          }
        }}
        title={
          confirm === "request"
            ? "Request approval"
            : confirm === "approve"
              ? "Approve this version"
              : "Reject this version"
        }
        data-testid="cv-confirm"
      >
        <div className="space-y-3 p-5 text-sm">
          {confirm === "request" && (
            <>
              <p>
                You&apos;re asking an authorized reviewer to approve{" "}
                <strong>{labelFor(selectedKey)}</strong>.
              </p>
              <p className="text-muted-foreground">
                This records a decision only. It does <strong>not</strong> publish, launch, or send
                anything.
              </p>
            </>
          )}
          {(confirm === "approve" || confirm === "reject") && approval && (
            <>
              <p>
                {confirm === "approve" ? "Approve" : "Reject"} the request for{" "}
                <strong>{labelFor(approvalVariantKey)}</strong>.
              </p>
              {confirm === "approve" && (
                <p className="text-muted-foreground">
                  Approving records your decision. It does <strong>not</strong> publish anything.
                </p>
              )}
              <label className="block text-xs font-medium">
                Reason (optional)
                <Textarea
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  rows={2}
                  className="mt-1"
                />
              </label>
            </>
          )}
          <div className="flex justify-end gap-2 pt-1">
            <Button
              variant="ghost"
              size="sm"
              disabled={busy !== null}
              onClick={() => {
                setConfirm(null);
                setReason("");
              }}
            >
              Cancel
            </Button>
            <Button
              size="sm"
              disabled={busy !== null}
              onClick={() =>
                confirm === "request"
                  ? void doRequest()
                  : void doDecide(confirm as "approve" | "reject")
              }
            >
              {busy !== null ? (
                <>
                  <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
                  Working…
                </>
              ) : confirm === "request" ? (
                "Send request"
              ) : confirm === "approve" ? (
                "Approve"
              ) : (
                "Reject"
              )}
            </Button>
          </div>
        </div>
      </Modal>
    </section>
  );
}

function VariantCard({
  variant,
  recommended,
  selected,
  interactive,
  saving,
  anySaving,
  onSelect,
}: {
  variant: SelectableVariantView;
  recommended: boolean;
  selected: boolean;
  interactive: boolean;
  saving: boolean;
  anySaving: boolean;
  onSelect: () => void;
}) {
  const body = (
    <>
      <div className="flex items-start justify-between gap-2">
        <span className="text-sm font-medium text-foreground">{variant.label}</span>
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-1">
          {recommended && (
            <StatusPill tone="ai" size="sm" icon={Sparkles}>
              AI pick
            </StatusPill>
          )}
          {selected && (
            <StatusPill tone="good" size="sm" icon={Check}>
              Your choice
            </StatusPill>
          )}
        </div>
      </div>
      {variant.preview ? (
        <p className="mt-1.5 whitespace-pre-wrap break-words text-sm text-muted-foreground">
          {variant.preview}
        </p>
      ) : (
        <p className="mt-1.5 text-xs italic text-muted-foreground">
          No preview available for this version.
        </p>
      )}
      {saving && (
        <span className="mt-1.5 inline-flex items-center gap-1 text-xs text-muted-foreground">
          <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
          Saving…
        </span>
      )}
    </>
  );

  const base = "rounded-lg border p-3";
  const chosen = selected ? "border-ai bg-ai-soft/30 ring-1 ring-ai-border" : "";

  if (!interactive) {
    return <li className={cn(base, chosen)}>{body}</li>;
  }
  return (
    <li>
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        aria-label={`${variant.label}${recommended ? ", AI recommended" : ""}${
          selected ? ", your current choice" : ""
        }`}
        disabled={anySaving}
        onClick={onSelect}
        className={cn(
          base,
          "w-full text-left transition-colors hover:border-ai/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60",
          chosen,
        )}
      >
        {body}
      </button>
    </li>
  );
}

function RecoverableError({ msg }: { msg: string }) {
  return (
    <p role="alert" className="flex items-start gap-1.5 text-xs text-bad">
      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
      <span>{msg}</span>
    </p>
  );
}
