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

import { useCallback, useEffect, useMemo, useState } from "react";

import { Surface } from "@/components/ui/surface";
import {
  ApiError,
  api,
  mediaUrl,
  type GatewayJob,
  type GatewayMode,
  type GatewayModel,
} from "@/lib/api";

const IMAGE_TASK = "image.generate";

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

  const [submitting, setSubmitting] = useState(false);
  const [job, setJob] = useState<GatewayJob | null>(null);
  const [genError, setGenError] = useState<string | null>(null);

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
    !submitting && description.trim().length > 0 && verifiedImageModels.length > 0;

  const generate = useCallback(async () => {
    if (!canGenerate) return;
    setSubmitting(true);
    setGenError(null);
    setJob(null);
    const prompt = composePrompt({ description, objective, audience, brandStyle });
    let modelIds: string[] | null = null;
    if (mode === "manual") modelIds = manualModelId ? [manualModelId] : null;
    else if (mode === "compare") modelIds = verifiedImageModels.map((m) => m.model_id);
    try {
      const result = await api.creativeGateway.generate({
        mode,
        task: IMAGE_TASK,
        prompt,
        model_ids: modelIds,
        aspect_ratio: aspectRatio,
        resolution: "standard",
      });
      setJob(result);
      void loadHistory();
    } catch (e) {
      if (e instanceof ApiError) {
        if (e.status === 409) setGenError(e.message || "That request couldn't be scheduled.");
        else if (e.status === 403)
          setGenError("You don't have permission to generate creatives in this workspace.");
        else if (e.status === 429)
          setGenError("You've reached your plan's generation limit for this period.");
        else setGenError(e.message || "Generation failed. Please try again.");
      } else {
        setGenError("Generation failed. Please try again.");
      }
    } finally {
      setSubmitting(false);
    }
  }, [
    canGenerate, description, objective, audience, brandStyle, mode, manualModelId,
    verifiedImageModels, aspectRatio, loadHistory,
  ]);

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
          {submitting ? "Generating…" : "Generate image"}
        </button>
        {genError && (
          <div className="mt-3 rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-700">
            {genError}
          </div>
        )}
      </div>

      {/* ---- Results ---- */}
      {job && (
        <Surface className="p-4">
          <div className="mb-3 flex items-center gap-2">
            <h2 className="text-sm font-semibold">Result</h2>
            <span
              className={`rounded px-2 py-0.5 text-xs ${
                job.status === "succeeded"
                  ? "bg-green-100 text-green-800"
                  : job.status === "partial"
                    ? "bg-amber-100 text-amber-800"
                    : "bg-red-100 text-red-800"
              }`}
            >
              {job.status}
            </span>
          </div>
          {job.explanation && (
            <p className="mb-3 text-sm text-[var(--muted-foreground,#64748b)]">{job.explanation}</p>
          )}
          <div className="grid gap-4 sm:grid-cols-2">
            {job.results.map((r) => (
              <div key={r.model_id} className="rounded-md border border-[var(--border,#e2e8f0)] p-3">
                {r.status === "succeeded" && r.image_url ? (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img
                    src={mediaUrl(r.image_url) ?? undefined}
                    alt={`Generated by ${r.model_id}`}
                    className="mb-2 w-full rounded"
                  />
                ) : (
                  <div className="mb-2 rounded bg-red-50 p-3 text-sm text-red-700">
                    {r.error || "This model didn't return an image."}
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
                {r.status === "succeeded" && r.image_url && (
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
            ))}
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
                  <span className="text-xs text-[var(--muted-foreground,#64748b)]">{h.status}</span>
                </li>
              );
            })}
          </ul>
        </Surface>
      )}
    </div>
  );
}
