/**
 * CS-3 — Creative Studio image workspace route.
 *
 * Drives the existing CS-1 generation gateway for a complete, business-friendly
 * image-generation experience (brief → auto/manual/compare model selection →
 * generate → preview + provenance + history).
 */

import { GatewayImageStudio } from "../_components/gateway-image-studio";

export const dynamic = "force-dynamic";

export default function StudioImagePage() {
  return (
    <div className="mx-auto max-w-5xl">
      <div className="mb-6">
        <p className="text-xs font-semibold uppercase tracking-wide text-[var(--muted-foreground,#64748b)]">
          Creative Studio
        </p>
        <h1 className="text-2xl font-semibold tracking-tight">Generate an image</h1>
        <p className="mt-1 text-sm text-[var(--muted-foreground,#64748b)]">
          Describe what you want. We pick a proven model (or you can), generate it, and show you the
          exact model, time and cost — no guesswork.
        </p>
      </div>
      <GatewayImageStudio />
    </div>
  );
}
