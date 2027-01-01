/**
 * CS-4.1b.5.1 (F2 · F3 · F4) — the single source of truth for how Creative Studio
 * gateway statuses are classified and presented. Components must not branch on raw
 * status strings themselves.
 *
 * Mirrors the backend state machine (apps/api/aicmo/modules/creative/gateway/service.py):
 *
 *   Job status   running · recovering                         → NOT terminal (the
 *                                                               backend still acts on
 *                                                               them; recovering can
 *                                                               still succeed)
 *                succeeded · partial · failed · outcome_unknown → terminal
 *                                                               (TERMINAL_JOB_STATUSES)
 *   Result phase prepared · provider_started · storage_pending · stored ·
 *                provider_failed · provider_unknown · result_unusable · result_lost
 *
 * Any value not listed (a future status) gets a NEUTRAL presentation that is neither
 * terminal nor successful, so it can never be mistaken for success or end monitoring
 * early. Internal values stay available to callers for diagnostics.
 */

export type StatusTone = "success" | "warning" | "danger" | "info" | "neutral";

export interface JobStatusPresentation {
  /** Short, plain-language badge text. */
  label: string;
  /** Plain-language explanation for the status notice. */
  message: string;
  tone: StatusTone;
  /** The backend will never change this status again. */
  terminal: boolean;
  /** At least one usable image exists. */
  successful: boolean;
}

export interface ResultStatusPresentation {
  label: string;
  message: string;
  tone: StatusTone;
  /** A stored image exists for this result. */
  hasImage: boolean;
}

const JOB_STATUSES: Readonly<Record<string, JobStatusPresentation>> = {
  running: {
    label: "Generating",
    message: "Your image is being generated.",
    tone: "info",
    terminal: false,
    successful: false,
  },
  recovering: {
    label: "Recovering",
    message: "We're working to recover your generated image. It won't be generated again.",
    tone: "warning",
    terminal: false,
    successful: false,
  },
  succeeded: {
    label: "Completed",
    message: "Your image is ready.",
    tone: "success",
    terminal: true,
    successful: true,
  },
  partial: {
    label: "Partly completed",
    message: "Some of your images are ready; the others couldn't be created.",
    tone: "warning",
    terminal: true,
    successful: true,
  },
  failed: {
    label: "Failed",
    message: "Your image couldn't be generated. You can try again.",
    tone: "danger",
    terminal: true,
    successful: false,
  },
  outcome_unknown: {
    label: "Status uncertain",
    message:
      "We couldn't confirm the generation outcome. We won't retry automatically, so check your generation history before trying again.",
    tone: "warning",
    terminal: true,
    successful: false,
  },
};

const UNKNOWN_JOB_STATUS: JobStatusPresentation = {
  label: "Status unavailable",
  message: "We can't confirm this generation's status yet.",
  tone: "neutral",
  terminal: false,
  successful: false,
};

const RESULT_PHASES: Readonly<Record<string, ResultStatusPresentation>> = {
  prepared: { label: "Generating", message: "This image is being generated.", tone: "info", hasImage: false },
  provider_started: { label: "Generating", message: "This image is being generated.", tone: "info", hasImage: false },
  storage_pending: {
    label: "Saving image",
    message: "This image was created and is being saved.",
    tone: "warning",
    hasImage: false,
  },
  stored: { label: "Completed", message: "This image is ready.", tone: "success", hasImage: true },
  provider_failed: {
    label: "Generation failed",
    message: "This image couldn't be generated.",
    tone: "danger",
    hasImage: false,
  },
  result_unusable: {
    label: "Generation failed",
    message: "The image service didn't return a usable image.",
    tone: "danger",
    hasImage: false,
  },
  result_lost: {
    label: "Image not saved",
    message: "This image was created but couldn't be saved.",
    tone: "danger",
    hasImage: false,
  },
  provider_unknown: {
    label: "Provider outcome uncertain",
    message: "We couldn't confirm whether this image was created. It won't be retried automatically.",
    tone: "warning",
    hasImage: false,
  },
};

// Rows written before CS-4.1a carry only the public row status.
const RESULT_STATUSES: Readonly<Record<string, ResultStatusPresentation>> = {
  running: RESULT_PHASES.provider_started,
  pending: RESULT_PHASES.storage_pending,
  succeeded: RESULT_PHASES.stored,
  failed: RESULT_PHASES.provider_failed,
  unknown: RESULT_PHASES.provider_unknown,
};

const UNKNOWN_RESULT: ResultStatusPresentation = {
  label: "Status unavailable",
  message: "We can't confirm this image's status yet.",
  tone: "neutral",
  hasImage: false,
};

function lookup<T>(table: Readonly<Record<string, T>>, key: string | null | undefined): T | undefined {
  return key && Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;
}

export function presentJobStatus(status: string): JobStatusPresentation {
  return lookup(JOB_STATUSES, status) ?? UNKNOWN_JOB_STATUS;
}

/** Only genuinely terminal statuses end monitoring; unknown ones never do. */
export function isTerminalJobStatus(status: string): boolean {
  return presentJobStatus(status).terminal;
}

/** The provider call itself is still in flight (as opposed to recovery, a terminal
 *  outcome, or an unknown status), so a generic "checking" message is accurate. */
export function isGeneratingJobStatus(status: string): boolean {
  return status === "running";
}

/** The image was generated and the backend is still recovering it (saving the image
 *  or recording its cost). Non-terminal, like `running`. Unknown statuses are neither. */
export function isRecoveringJobStatus(status: string): boolean {
  return status === "recovering";
}

export function presentResult(result: { status: string; phase?: string | null }): ResultStatusPresentation {
  return lookup(RESULT_PHASES, result.phase) ?? lookup(RESULT_STATUSES, result.status) ?? UNKNOWN_RESULT;
}

/** Appended when this response or check came from an idempotent replay. */
export const REPLAY_NOTE = "This was already requested, so nothing new was generated or charged.";

/** The status notice: the job's own message, plus the replay note when relevant. */
export function jobNotice(status: string, opts: { replayed: boolean }): string {
  const base = presentJobStatus(status).message;
  return opts.replayed ? `${base} ${REPLAY_NOTE}` : base;
}

/** Tailwind classes per tone (kept here so badge colour can't drift from meaning). */
export const TONE_BADGE_CLASS: Readonly<Record<StatusTone, string>> = {
  success: "bg-green-100 text-green-800",
  warning: "bg-amber-100 text-amber-800",
  danger: "bg-red-100 text-red-800",
  info: "bg-blue-100 text-blue-800",
  neutral: "bg-slate-100 text-slate-700",
};

export const TONE_PANEL_CLASS: Readonly<Record<StatusTone, string>> = {
  success: "bg-green-50 text-green-800",
  warning: "bg-amber-50 text-amber-800",
  danger: "bg-red-50 text-red-700",
  info: "bg-blue-50 text-blue-800",
  neutral: "bg-slate-50 text-slate-700",
};
