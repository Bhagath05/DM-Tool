/**
 * P0-6B — Business Brain know/don't-know keys render as plain-English labels,
 * never raw backend field keys. The KNOW/DON'T-KNOW framework is unchanged; only
 * the wording is humanized.
 */

import { describe, expect, it } from "vitest";

import { brainKeyLabel } from "./business-brain-panel";

describe("brainKeyLabel", () => {
  it("maps profile field keys to human labels", () => {
    expect(brainKeyLabel("business_name")).toBe("Business name");
    expect(brainKeyLabel("target_audience")).toBe("Target audience");
    expect(brainKeyLabel("brand_tone")).toBe("Brand voice");
    expect(brainKeyLabel("products_services")).toBe("Products & services");
  });

  it("maps evidence-domain keys to human labels", () => {
    expect(brainKeyLabel("evidence:audience")).toBe("Audience insights");
    expect(brainKeyLabel("evidence:market")).toBe("Market insights");
    expect(brainKeyLabel("evidence:business")).toBe("Verified business facts");
  });

  it("humanizes an unmapped evidence key instead of showing it raw", () => {
    const out = brainKeyLabel("evidence:pricing_power");
    expect(out).toBe("Pricing power insights");
    expect(out).not.toContain("evidence:");
    expect(out).not.toContain("_");
  });

  it("humanizes any other unmapped key (never leaks snake_case or colons)", () => {
    const out = brainKeyLabel("some_new_field");
    expect(out).toBe("Some new field");
    expect(out).not.toContain("_");
  });
});
