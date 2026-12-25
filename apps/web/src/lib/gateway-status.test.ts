/**
 * CS-4.1b.5.1 (F2 · F3 · F4) — the centralized gateway status mapping. Pure tests.
 */

import { describe, expect, it } from "vitest";

import {
  REPLAY_NOTE,
  TONE_BADGE_CLASS,
  TONE_PANEL_CLASS,
  isGeneratingJobStatus,
  isRecoveringJobStatus,
  isTerminalJobStatus,
  jobNotice,
  presentJobStatus,
  presentResult,
} from "./gateway-status";

// Every job status the backend can return (service.py JOB_* constants, minus the
// DB-only `pending` server_default that code never writes).
const BACKEND_JOB_STATUSES = ["running", "recovering", "succeeded", "partial", "failed", "outcome_unknown"];
const BACKEND_TERMINAL = new Set(["succeeded", "partial", "failed", "outcome_unknown"]); // TERMINAL_JOB_STATUSES
// Every result phase the backend writes (service.py PHASE_*), and their public row statuses.
const BACKEND_PHASES = [
  "prepared", "provider_started", "storage_pending", "stored",
  "provider_failed", "provider_unknown", "result_unusable", "result_lost",
];
const BACKEND_ROW_STATUSES = ["running", "pending", "succeeded", "failed", "unknown"];

const SUCCESS_WORDS = /\b(ready|completed?|success|done)\b/i;

describe("presentJobStatus — every backend job status", () => {
  it.each([
    ["running", "Generating", /being generated/i, "info"],
    ["recovering", "Recovering", /working to recover your generated image/i, "warning"],
    ["succeeded", "Completed", /^your image is ready\.$/i, "success"],
    ["partial", "Partly completed", /some of your images are ready/i, "warning"],
    ["failed", "Failed", /couldn't be generated/i, "danger"],
    ["outcome_unknown", "Status uncertain", /couldn't confirm the generation outcome/i, "warning"],
  ] as const)("%s → %s", (status, label, message, tone) => {
    const p = presentJobStatus(status);
    expect(p.label).toBe(label);
    expect(p.message).toMatch(message);
    expect(p.tone).toBe(tone);
  });

  it("covers every backend status with its own (non-fallback) presentation", () => {
    const fallback = presentJobStatus("__not_a_status__");
    for (const s of BACKEND_JOB_STATUSES) expect(presentJobStatus(s)).not.toBe(fallback);
  });

  it("terminal classification matches the backend's TERMINAL_JOB_STATUSES exactly", () => {
    for (const s of BACKEND_JOB_STATUSES) {
      expect(isTerminalJobStatus(s), s).toBe(BACKEND_TERMINAL.has(s));
    }
  });

  it("only `running` counts as still generating (recovery and unknown statuses do not)", () => {
    for (const s of [...BACKEND_JOB_STATUSES, "__unknown__"]) {
      expect(isGeneratingJobStatus(s), s).toBe(s === "running");
    }
  });

  // FF-6 — the recovering classification lives here, not in the component.
  it("only `recovering` counts as recovering (running, terminal and unknown statuses do not)", () => {
    for (const s of [...BACKEND_JOB_STATUSES, "__unknown__", "RECOVERING", "", "__proto__"]) {
      expect(isRecoveringJobStatus(s), s).toBe(s === "recovering");
    }
    const p = presentJobStatus("recovering");
    expect(p.terminal).toBe(false); // recovery can still succeed → keep monitoring
    expect(p.successful).toBe(false);
    expect(p.message).not.toMatch(SUCCESS_WORDS);
  });

  it("each backend status is exactly one of generating / recovering / terminal; unknown is none", () => {
    for (const s of BACKEND_JOB_STATUSES) {
      const classes = [isGeneratingJobStatus(s), isRecoveringJobStatus(s), isTerminalJobStatus(s)];
      expect(classes.filter(Boolean), s).toHaveLength(1);
    }
    for (const s of ["queued", "pending", "reticulating", "constructor"]) {
      expect([isGeneratingJobStatus(s), isRecoveringJobStatus(s), isTerminalJobStatus(s)], s)
        .toEqual([false, false, false]); // neutral: keep monitoring, no recovery or success wording
    }
  });

  it("only succeeded/partial count as successful, and only they use success wording", () => {
    for (const s of BACKEND_JOB_STATUSES) {
      const p = presentJobStatus(s);
      const successful = s === "succeeded" || s === "partial";
      expect(p.successful, s).toBe(successful);
      if (!successful) {
        expect(p.message, s).not.toMatch(SUCCESS_WORDS);
        expect(p.label, s).not.toMatch(SUCCESS_WORDS);
        expect(p.tone, s).not.toBe("success");
      }
    }
  });
});

describe("presentJobStatus — unknown future statuses", () => {
  it.each(["queued", "pending", "", "SUCCEEDED", "constructor", "__proto__", "toString"])(
    "%j gets a safe neutral fallback that is never success and never terminal",
    (status) => {
      const p = presentJobStatus(status);
      expect(p.label).toBe("Status unavailable");
      expect(p.tone).toBe("neutral");
      expect(p.successful).toBe(false);
      expect(p.terminal).toBe(false);
      expect(isTerminalJobStatus(status)).toBe(false);
      expect(p.message).not.toMatch(SUCCESS_WORDS);
    },
  );
});

describe("presentResult — per-image status", () => {
  it.each([
    ["prepared", "running", "Generating", false],
    ["provider_started", "running", "Generating", false],
    ["storage_pending", "pending", "Saving image", false],
    ["stored", "succeeded", "Completed", true],
    ["provider_failed", "failed", "Generation failed", false],
    ["result_unusable", "failed", "Generation failed", false],
    ["result_lost", "failed", "Image not saved", false],
    ["provider_unknown", "unknown", "Provider outcome uncertain", false],
  ] as const)("phase %s → %s", (phase, status, label, hasImage) => {
    const p = presentResult({ phase, status });
    expect(p.label).toBe(label);
    expect(p.hasImage).toBe(hasImage);
  });

  it("covers every backend phase and every public row status", () => {
    const fallback = presentResult({ status: "__x__" });
    for (const phase of BACKEND_PHASES) expect(presentResult({ phase, status: "__x__" })).not.toBe(fallback);
    for (const status of BACKEND_ROW_STATUSES) expect(presentResult({ status })).not.toBe(fallback);
  });

  it("falls back to the public row status for rows without a phase", () => {
    expect(presentResult({ status: "succeeded" }).label).toBe("Completed");
    expect(presentResult({ status: "pending", phase: null }).label).toBe("Saving image");
    expect(presentResult({ status: "unknown" }).label).toBe("Provider outcome uncertain");
  });

  it("the phase wins over the row status, and unknown values never claim an image", () => {
    expect(presentResult({ phase: "storage_pending", status: "succeeded" }).hasImage).toBe(false);
    const p = presentResult({ phase: "mystery", status: "mystery" });
    expect(p.label).toBe("Status unavailable");
    expect(p.tone).toBe("neutral");
    expect(p.hasImage).toBe(false);
  });

  it("uses only fixed plain-language text (never a raw provider/database message)", () => {
    for (const phase of BACKEND_PHASES) {
      const { message } = presentResult({ phase, status: "failed" });
      expect(message).not.toMatch(/error|exception|sql|psycopg|openai|traceback|\d{3}/i);
    }
  });
});

describe("jobNotice — the status notice", () => {
  it("is exactly the job's own message for a fresh request", () => {
    for (const s of BACKEND_JOB_STATUSES) {
      expect(jobNotice(s, { replayed: false })).toBe(presentJobStatus(s).message);
    }
  });

  it("appends a status-neutral replay note (never a success claim) for replays", () => {
    expect(REPLAY_NOTE).not.toMatch(SUCCESS_WORDS);
    for (const s of BACKEND_JOB_STATUSES) {
      expect(jobNotice(s, { replayed: true })).toBe(`${presentJobStatus(s).message} ${REPLAY_NOTE}`);
    }
    expect(jobNotice("failed", { replayed: true })).not.toMatch(SUCCESS_WORDS);
  });
});

describe("badge / message consistency", () => {
  it("every tone has badge and panel classes, so colour always matches meaning", () => {
    for (const s of [...BACKEND_JOB_STATUSES, "__unknown__"]) {
      const { tone } = presentJobStatus(s);
      expect(TONE_BADGE_CLASS[tone]).toBeTruthy();
      expect(TONE_PANEL_CLASS[tone]).toBeTruthy();
    }
    expect(TONE_BADGE_CLASS.success).toMatch(/green/);
    expect(TONE_BADGE_CLASS.danger).toMatch(/red/);
  });

  it("a status's badge tone and message agree on success vs non-success", () => {
    for (const s of BACKEND_JOB_STATUSES) {
      const p = presentJobStatus(s);
      expect(p.tone === "success", s).toBe(s === "succeeded");
      expect(p.message.startsWith("Your image is ready"), s).toBe(s === "succeeded");
    }
  });
});
