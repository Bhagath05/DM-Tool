"use client";

/**
 * CS-3 — Creative Studio image workspace.
 *
 * A business-first image-generation flow driven by the existing CS-1 gateway
 * (capability registry + explainable auto/manual/compare selection). The user
 * describes an outcome in plain language; the server picks (or the user picks)
 * a VERIFIED model; the job runs through the gateway and the result is previewed
 * with its real provenance and cost. No fake model alternatives are ever shown,
 * and cost is only displayed when it is backed by real usage data.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { Surface } from "@/components/ui/surface";
import {
  ApiError,
  api,
  mediaUrl,
  type GatewayGenerateRequest,
  type GatewayJob,
  type GatewayMode,
  type GatewayModel,
} from "@/lib/api";
import {
  GenerationCancelledError,
  SubmissionUnconfirmedError,
  attemptFor,
  pollUntilSettled,
  submitAttempt,
  type GenerationAttempt,
} from "@/lib/gateway-generation";
import {
  TONE_BADGE_CLASS,
  TONE_PANEL_CLASS,
  isGeneratingJobStatus,
  isRecoveringJobStatus,
  isTerminalJobStatus,
  jobNotice,
  presentJobStatus,
  presentResult,
} from "@/lib/gateway-status";

const IMAGE_TASK = "image.generate";

/** CS-4.1b.4 — where a Generate action is in its lifecycle. */
type Phase =
  | "idle"
  | "submitting" // request in flight
  | "retrying" // connection dropped; re-sending the SAME request
  | "reconnecting" // the server says this request is already running
  | "checking" // checking on that running request
  | "paused" // status checks paused; the image may still be generating
  | "unconfirmed"; // retries exhausted; the request may or may not exist

const BUSY_PHASES: ReadonlySet<Phase> = new Set(["submitting", "retrying", "reconnecting", "checking"]);

// Transient, request-level messages only. Anything describing a JOB's state comes
// from `presentJobStatus` / `jobNotice` (lib/gateway-status.ts), never from here.
const MSG = {
  retrying: "Connection interrupted — safely checking on your request…",
  reconnecting: "This image is already being created. Reconnecting to it…",
  checking: "Checking on your image…",
  unconfirmed:
    "We couldn't confirm whether your image was created — it may still be in progress. Check again to find out; it won't create a second image.",
  paused:
    "Status checks paused. Your image may still be generating — it will appear in your history when it's ready.",
  pausedRecovering:
    "Status checks paused. We're still working to recover your generated image — check again in a little while.",
  lost: "We can't check on this image any more. If it was created, it will appear in your generation history.",
  keyReused: "Something changed while we were sending your request. Please press Generate again.",
} as const;

function submitErrorMessage(e: unknown): string {
  if (e instanceof ApiError) {
    const code =
      e.body && typeof e.body === "object" && "code" in e.body
        ? (e.body as { code?: unknown }).code
        : undefined;
    if (e.status === 409 && code === "idempotency_key_reused") return MSG.keyReused;
    if (e.status === 409) return e.message || "That request couldn't be scheduled.";
    if (e.status === 403) return "You don't have permission to generate creatives in this workspace.";
    // CS-4.3.3 — fixed copy keyed on the server's error code for the daily cap /
    // org budget; nothing here computes or estimates limits, credits or costs.
    if (e.status === 429 && code === "daily_image_limit_reached") {
      return "You've reached today's image-generation limit. It resets at midnight UTC.";
    }
    if (e.status === 402 && code === "org_budget_unverifiable") {
      return "Image generation is paused for your organization because its spending limit can't be verified yet. Please contact your administrator.";
    }
    if (e.status === 429) return "You're generating too quickly — please wait a minute and try again.";
    if (e.status === 400) return "Something went wrong sending your request. Please press Generate again.";
    return e.message || "Generation failed. Please try again.";
  }
  return "Generation failed. Please try again.";
}

const OBJECTIVES = [
  { value: "", label: "No specific objective" },
  { value: "get more leads", label: "Get more leads" },
  { value: "drive more sales", label: "Drive more sales" },
  { value: "grow brand awareness", label: "Grow brand awareness" },
  { value: "promote an event or launch", label: "Promote an event / launch" },
];

function composePrompt(input: {
  description: string;
  objective: string;
  audience: string;
  brandStyle: string;
}): string {
  const parts = [input.description.trim()];
  if (input.audience.trim()) parts.push(`Audience: ${input.audience.trim()}.`);
  if (input.objective.trim()) parts.push(`Goal: ${input.objective.trim()}.`);
  if (input.brandStyle.trim()) parts.push(`Brand / style: ${input.brandStyle.trim()}.`);
  return parts.filter(Boolean).join(" ");
}

function dollars(cents: number | null | undefined): string | null {
  if (cents === null || cents === undefined) return null;
  return `$${(cents / 100).toFixed(2)}`;
}

export function GatewayImageStudio() {
  const [models, setModels] = useState<GatewayModel[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [description, setDescription] = useState("");
  const [objective, setObjective] = useState("");
  const [audience, setAudience] = useState("");
  const [brandStyle, setBrandStyle] = useState("");
  const [aspectRatio, setAspectRatio] = useState("1:1");

  const [mode, setMode] = useState<GatewayMode>("auto");
  const [manualModelId, setManualModelId] = useState<string>("");

  const [phase, setPhase] = useState<Phase>("idle");
  const [notice, setNotice] = useState<string | null>(null);
  const [job, setJob] = useState<GatewayJob | null>(null);
  const [genError, setGenError] = useState<string | null>(null);

  // CS-4.1b.4 — refs, not state, so guards hold within the same frame.
  const inFlightRef = useRef(false); // a request is being sent right now
  // The attempt whose outcome is still open (in flight, running, or unconfirmed).
  // Its key is only ever re-sent with its own frozen payload.
  const unresolvedRef = useRef<GenerationAttempt | null>(null);
  const pollRef = useRef<{ jobId: string; controller: AbortController } | null>(null);
  const pendingPollRef = useRef<{
    jobId: string;
    location: string | null;
    retryAfter: string | null;
    replayed: boolean;
    lastStatus: string; // last observed job status (e.g. running / recovering)
  } | null>(null);
  const lifecycleRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const lifecycle = new AbortController();
    lifecycleRef.current = lifecycle;
    return () => {
      // Leaving the page stops retries and status checks. It never submits
      // anything, and an in-flight request is left to finish server-side.
      lifecycle.abort();
      pollRef.current?.controller.abort();
      pollRef.current = null;
    };
  }, []);

  const busy = BUSY_PHASES.has(phase);

  const [history, setHistory] = useState<GatewayJob[]>([]);

  const imageModels = useMemo(
    () => (models ?? []).filter((m) => m.task === IMAGE_TASK),
    [models],
  );
  const verifiedImageModels = useMemo(
    () => imageModels.filter((m) => m.available),
    [imageModels],
  );
  const canCompare = verifiedImageModels.length >= 2;

  const aspectOptions = useMemo(() => {
    const set = new Set<string>();
    for (const m of verifiedImageModels) for (const a of m.aspect_ratios) set.add(a);
    return set.size ? Array.from(set) : ["1:1", "4:5", "9:16", "16:9"];
  }, [verifiedImageModels]);

  const estCents = useMemo(() => {
    if (mode === "manual" && manualModelId) {
      return verifiedImageModels.find((m) => m.model_id === manualModelId)?.cost_cents ?? null;
    }
    return verifiedImageModels[0]?.cost_cents ?? null;
  }, [mode, manualModelId, verifiedImageModels]);

  const loadHistory = useCallback(async () => {
    try {
      setHistory(await api.creativeGateway.history());
    } catch {
      /* history is non-critical; ignore */
    }
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const list = await api.creativeGateway.listModels();
        if (!active) return;
        setModels(list);
        const firstVerified = list.find((m) => m.task === IMAGE_TASK && m.available);
        if (firstVerified) setManualModelId(firstVerified.model_id);
      } catch (e) {
        if (!active) return;
        setLoadError(
          e instanceof ApiError && e.status === 409
            ? "The Creative Studio isn't enabled in this environment yet."
            : "Couldn't load the available models. Please try again.",
        );
      }
    })();
    void loadHistory();
    return () => {
      active = false;
    };
  }, [loadHistory]);

  // Compare is only valid with >=2 verified models; fall back to auto otherwise.
  useEffect(() => {
    if (mode === "compare" && !canCompare) setMode("auto");
  }, [mode, canCompare]);

  const noVerified = models !== null && verifiedImageModels.length === 0;
  const unavailableReason =
    imageModels.find((m) => !m.available)?.unavailable_reason ??
    "Image generation isn't available yet.";

  const canGenerate =
    !busy && description.trim().length > 0 && verifiedImageModels.length > 0;

  /** The job reached a TERMINAL status: show it, close the attempt (its key is
   *  retired). The notice always describes the job's actual status. */
  const settle = useCallback(
    (settled: GatewayJob, replayed: boolean) => {
      unresolvedRef.current = null;
      pendingPollRef.current = null;
      setJob(settled);
      setNotice(jobNotice(settled.status, { replayed }));
      setPhase("idle");
      void loadHistory();
    },
    [loadHistory],
  );

  /** Monitor an existing job until it is terminal (CS-4.1b.5.1 F3: `recovering` is
   *  not terminal). Read-only: never submits a generation, never mints a key. */
  const startPolling = useCallback(
    (
      jobId: string,
      location: string | null,
      retryAfter: string | null,
      replayed: boolean,
      lastSeenStatus: string,
    ) => {
      if (pollRef.current?.jobId === jobId) return; // one loop per job
      pollRef.current?.controller.abort();
      const controller = new AbortController();
      lifecycleRef.current?.signal.addEventListener("abort", () => controller.abort(), {
        once: true,
      });
      pollRef.current = { jobId, controller };
      let lastStatus = lastSeenStatus;
      const remember = () => {
        pendingPollRef.current = { jobId, location, retryAfter, replayed, lastStatus };
      };
      remember();
      setPhase("reconnecting");
      void (async () => {
        const outcome = await pollUntilSettled(jobId, location, retryAfter, {
          poll: api.creativeGateway.pollJob,
          signal: controller.signal,
          onCheck: () => {
            setPhase("checking");
            if (isGeneratingJobStatus(lastStatus)) setNotice(MSG.checking);
          },
          onUpdate: (current) => {
            lastStatus = current.status;
            remember();
            if (!isGeneratingJobStatus(current.status)) {
              // e.g. `recovering`: show what exists and keep monitoring.
              setJob(current);
              setNotice(jobNotice(current.status, { replayed }));
            }
          },
        });
        if (pollRef.current?.controller === controller) pollRef.current = null;
        if (outcome.kind === "cancelled") return;
        if (outcome.kind === "settled") {
          settle(outcome.job, replayed);
        } else if (outcome.kind === "paused") {
          // NOT a failure: the same job may still finish; "Check status" resumes it.
          setPhase("paused");
          setNotice(isRecoveringJobStatus(lastStatus) ? MSG.pausedRecovering : MSG.paused);
        } else {
          unresolvedRef.current = null;
          pendingPollRef.current = null;
          setPhase("idle");
          setNotice(null);
          setGenError(MSG.lost);
        }
      })();
    },
    [settle],
  );

  /** Send one attempt (its key + frozen payload); retries reuse both verbatim. */
  const runAttempt = useCallback(
    async (attempt: GenerationAttempt) => {
      if (inFlightRef.current) return; // same-frame double click
      inFlightRef.current = true;
      unresolvedRef.current = attempt;
      setPhase("submitting");
      setGenError(null);
      setNotice(null);
      setJob(null);
      try {
        const submission = await submitAttempt(attempt, {
          submit: api.creativeGateway.submit,
          lifecycle: lifecycleRef.current?.signal,
          onRetry: () => {
            setPhase("retrying");
            setNotice(MSG.retrying);
          },
        });
        const submitted = submission.job;
        if (submission.httpStatus === 202 || !isTerminalJobStatus(submitted.status)) {
          // Running, or e.g. `recovering` (storage/accounting still pending): keep
          // monitoring the SAME job rather than treating it as finished.
          if (isGeneratingJobStatus(submitted.status)) {
            setNotice(submitted.replayed ? MSG.reconnecting : MSG.checking);
          } else {
            setJob(submitted);
            setNotice(jobNotice(submitted.status, { replayed: submitted.replayed }));
          }
          startPolling(
            submitted.id,
            submission.location,
            submission.retryAfter,
            submitted.replayed,
            submitted.status,
          );
          return;
        }
        settle(submitted, submitted.replayed);
      } catch (e) {
        if (e instanceof GenerationCancelledError) return;
        if (e instanceof SubmissionUnconfirmedError) {
          setPhase("unconfirmed"); // keep the attempt: "Check again" re-sends it
          setNotice(null);
          setGenError(MSG.unconfirmed);
          return;
        }
        unresolvedRef.current = null; // a definitive answer: nothing pending
        setPhase("idle");
        setNotice(null);
        setGenError(submitErrorMessage(e));
      } finally {
        inFlightRef.current = false;
      }
    },
    [settle, startPolling],
  );

  const generate = useCallback(async () => {
    if (!canGenerate || inFlightRef.current) return;
    const prompt = composePrompt({ description, objective, audience, brandStyle });
    let modelIds: string[] | null = null;
    if (mode === "manual") modelIds = manualModelId ? [manualModelId] : null;
    else if (mode === "compare") modelIds = verifiedImageModels.map((m) => m.model_id);
    const payload: GatewayGenerateRequest = {
      mode,
      task: IMAGE_TASK,
      prompt,
      model_ids: modelIds,
      aspect_ratio: aspectRatio,
      resolution: "standard",
    };
    // Same request as an unresolved one → retry it (same key). Anything else →
    // a new generation with a brand-new key, even for an identical prompt.
    await runAttempt(attemptFor(payload, unresolvedRef.current));
  }, [
    canGenerate, description, objective, audience, brandStyle, mode, manualModelId,
    verifiedImageModels, aspectRatio, runAttempt,
  ]);

  /** "Check again" after an unconfirmed request: re-send the SAME attempt. */
  const checkAgain = useCallback(() => {
    if (unresolvedRef.current) void runAttempt(unresolvedRef.current);
  }, [runAttempt]);

  /** "Check status" after polling paused: watch the SAME job again (GET only). */
  const checkStatus = useCallback(() => {
    const pending = pendingPollRef.current;
    if (!pending) return;
    if (isGeneratingJobStatus(pending.lastStatus)) setNotice(MSG.checking);
    startPolling(
      pending.jobId,
      pending.location,
      pending.retryAfter,
      pending.replayed,
      pending.lastStatus,
    );
  }, [startPolling]);

  return (
    <div className="space-y-6">
      {loadError && (
        <div className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-800">
          {loadError}
        </div>
      )}

      {/* ---- Brief ---- */}
      <Surface className="p-4">
        <h2 className="mb-1 text-sm font-semibold">Describe what you want to create</h2>
        <p className="mb-3 text-xs text-[var(--muted-foreground,#64748b)]">
          Plain language is best — e.g. &ldquo;a warm photo of a latte on a wooden table for a
          weekend promo.&rdquo;
        </p>
        <textarea
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="Describe the image you want…"
          rows={3}
          className="w-full rounded-md border border-[var(--border,#e2e8f0)] px-3 py-2 text-sm"
          aria-label="Image description"
        />
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="block text-xs font-medium">
            Business objective
            <select
              value={objective}
              onChange={(e) => setObjective(e.target.value)}
              className="mt-1 w-full rounded-md border border-[var(--border,#e2e8f0)] px-3 py-2 text-sm"
            >
              {OBJECTIVES.map((o) => (
                <option key={o.value} value={o.value}>{o.label}</option>
              ))}
            </select>
          </label>
          <label className="block text-xs font-medium">
            Audience (optional)
            <input
              value={audience}
              onChange={(e) => setAudience(e.target.value)}
              placeholder="e.g. local coffee lovers"
              className="mt-1 w-full rounded-md border border-[var(--border,#e2e8f0)] px-3 py-2 text-sm"
            />
          </label>
          <label className="block text-xs font-medium">
            Brand / style guidance (optional)
            <input
              value={brandStyle}
              onChange={(e) => setBrandStyle(e.target.value)}
              placeholder="e.g. cozy, earthy tones, minimal"
              className="mt-1 w-full rounded-md border border-[var(--border,#e2e8f0)] px-3 py-2 text-sm"
            />
          </label>
          <label className="block text-xs font-medium">
            Aspect ratio
            <select
              value={aspectRatio}
              onChange={(e) => setAspectRatio(e.target.value)}
              className="mt-1 w-full rounded-md border border-[var(--border,#e2e8f0)] px-3 py-2 text-sm"
            >
              {aspectOptions.map((a) => (
                <option key={a} value={a}>{a}</option>
              ))}
            </select>
          </label>
        </div>
      </Surface>

      {/* ---- Model selection ---- */}
      <Surface className="p-4">
        <h2 className="mb-2 text-sm font-semibold">How should we pick the model?</h2>
        {noVerified ? (
          <div className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-800">
            {unavailableReason} Image generation is disabled until it&rsquo;s configured.
          </div>
        ) : (
          <>
            <div className="flex flex-wrap gap-2" role="radiogroup" aria-label="Model selection mode">
              {([
                ["auto", "Automatic"],
                ["manual", "Choose a model"],
                ["compare", "Compare"],
              ] as [GatewayMode, string][]).map(([value, label]) => {
                const disabled = value === "compare" && !canCompare;
                return (
                  <button
                    key={value}
                    type="button"
                    role="radio"
                    aria-checked={mode === value}
                    disabled={disabled}
                    title={disabled ? "Compare needs at least two available models." : undefined}
                    onClick={() => setMode(value)}
                    className={`rounded-md border px-3 py-1.5 text-sm ${
                      mode === value
                        ? "border-[var(--primary,#2563eb)] bg-[var(--primary,#2563eb)] text-white"
                        : "border-[var(--border,#e2e8f0)]"
                    } ${disabled ? "cursor-not-allowed opacity-50" : ""}`}
                  >
                    {label}
                  </button>
                );
              })}
            </div>

            {mode === "auto" && (
              <p className="mt-3 text-sm text-[var(--muted-foreground,#64748b)]">
                We&rsquo;ll automatically pick the best available image model for you
                {verifiedImageModels[0] ? ` (currently ${verifiedImageModels[0].display_name})` : ""}.
                You&rsquo;ll see the exact model and why it was chosen with your result.
              </p>
            )}

            {mode === "manual" && (
              <div className="mt-3">
                <select
                  value={manualModelId}
                  onChange={(e) => setManualModelId(e.target.value)}
                  aria-label="Model"
                  className="w-full rounded-md border border-[var(--border,#e2e8f0)] px-3 py-2 text-sm sm:w-auto"
                >
                  {verifiedImageModels.map((m) => (
                    <option key={m.model_id} value={m.model_id}>
                      {m.display_name} ({m.provider})
                    </option>
                  ))}
                </select>
                {verifiedImageModels.length === 1 && (
                  <p className="mt-2 text-xs text-[var(--muted-foreground,#64748b)]">
                    Only one image model is available right now. More arrive in a later update.
                  </p>
                )}
              </div>
            )}

            {mode === "compare" && (
              <p className="mt-3 text-sm text-[var(--muted-foreground,#64748b)]">
                We&rsquo;ll run {verifiedImageModels.length} available models and show the results
                side by side.
              </p>
            )}

            {estCents !== null && (
              <p className="mt-3 text-xs text-[var(--muted-foreground,#64748b)]">
                Estimated cost: about {dollars(estCents)} per image. You&rsquo;ll see the actual
                cost after it runs.
              </p>
            )}
          </>
        )}
      </Surface>

      {/* ---- Generate ---- */}
      <div>
        <button
          type="button"
          onClick={() => void generate()}
          disabled={!canGenerate}
          className="rounded-md bg-[var(--primary,#2563eb)] px-5 py-2.5 text-sm font-medium text-white disabled:opacity-50"
        >
          {phase === "submitting" || phase === "retrying"
            ? "Generating…"
            : phase === "reconnecting" || phase === "checking"
              ? "Checking…"
              : "Generate image"}
        </button>
        {notice && (
          <div
            role="status"
            aria-live="polite"
            className="mt-3 rounded-md border border-[var(--border,#e2e8f0)] bg-[var(--muted,#f1f5f9)] p-3 text-sm"
          >
            {notice}
            {phase === "paused" && (
              <button
                type="button"
                onClick={checkStatus}
                className="ml-2 font-medium text-[var(--primary,#2563eb)] underline"
              >
                Check status
              </button>
            )}
          </div>
        )}
        {genError && (
          <div className="mt-3 rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-700">
            {genError}
            {phase === "unconfirmed" && (
              <button
                type="button"
                onClick={checkAgain}
                className="ml-2 font-medium underline"
              >
                Check again
              </button>
            )}
          </div>
        )}
      </div>

      {/* ---- Results ---- */}
      {job && (
        <Surface className="p-4">
          <div className="mb-3 flex items-center gap-2">
            <h2 className="text-sm font-semibold">Result</h2>
            <span
              data-status={job.status}
              className={`rounded px-2 py-0.5 text-xs ${
                TONE_BADGE_CLASS[presentJobStatus(job.status).tone]
              }`}
            >
              {presentJobStatus(job.status).label}
            </span>
          </div>
          {job.explanation && (
            <p className="mb-3 text-sm text-[var(--muted-foreground,#64748b)]">{job.explanation}</p>
          )}
          <div className="grid gap-4 sm:grid-cols-2">
            {job.results.map((r) => {
              const result = presentResult(r);
              const showImage = result.hasImage && Boolean(r.image_url);
              return (
              <div key={r.model_id} className="rounded-md border border-[var(--border,#e2e8f0)] p-3">
                {showImage ? (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img
                    src={mediaUrl(r.image_url) ?? undefined}
                    alt={`Generated by ${r.model_id}`}
                    className="mb-2 w-full rounded"
                  />
                ) : (
                  <div
                    data-phase={r.phase ?? r.status}
                    className={`mb-2 rounded p-3 text-sm ${TONE_PANEL_CLASS[result.tone]}`}
                  >
                    <span className="font-medium">{result.label}.</span> {result.message}
                  </div>
                )}
                <dl className="text-xs text-[var(--muted-foreground,#64748b)]">
                  <div><span className="font-medium">Model:</span> {r.model_id}</div>
                  <div><span className="font-medium">Provider:</span> {r.provider}</div>
                  {r.width && r.height && (
                    <div><span className="font-medium">Size:</span> {r.width}×{r.height}</div>
                  )}
                  {r.duration_ms !== null && (
                    <div><span className="font-medium">Time:</span> {(r.duration_ms / 1000).toFixed(1)}s</div>
                  )}
                  {dollars(r.cost_cents) && (
                    <div><span className="font-medium">Cost:</span> {dollars(r.cost_cents)}</div>
                  )}
                  {r.usage_tokens !== null && r.usage_tokens !== undefined && (
                    <div><span className="font-medium">Tokens used:</span> {r.usage_tokens.toLocaleString()}</div>
                  )}
                </dl>
                {showImage && (
                  <a
                    href={mediaUrl(r.image_url) ?? undefined}
                    target="_blank"
                    rel="noreferrer"
                    className="mt-2 inline-block text-xs font-medium text-[var(--primary,#2563eb)] underline"
                  >
                    Open full size
                  </a>
                )}
              </div>
              );
            })}
          </div>
          <p className="mt-3 text-xs text-[var(--muted-foreground,#64748b)]">
            Saved to your generation history below. Opening generated images in the layer editor and
            sending them through the approval workflow arrive in the next Creative Studio milestone.
          </p>
        </Surface>
      )}

      {/* ---- History ---- */}
      {history.length > 0 && (
        <Surface className="p-4">
          <h2 className="mb-3 text-sm font-semibold">Recent generations</h2>
          <ul className="space-y-2">
            {history.slice(0, 10).map((h) => {
              const first = h.results.find((r) => r.image_url);
              return (
                <li key={h.id} className="flex items-center gap-3 text-sm">
                  {first?.image_url ? (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img src={mediaUrl(first.image_url) ?? undefined} alt="" className="h-10 w-10 rounded object-cover" />
                  ) : (
                    <div className="h-10 w-10 rounded bg-[var(--muted,#f1f5f9)]" />
                  )}
                  <span className="flex-1 truncate">{h.explanation || h.task}</span>
                  <span
                    data-status={h.status}
                    className="text-xs text-[var(--muted-foreground,#64748b)]"
                  >
                    {presentJobStatus(h.status).label}
                  </span>
                </li>
              );
            })}
          </ul>
        </Surface>
      )}
    </div>
  );
}
