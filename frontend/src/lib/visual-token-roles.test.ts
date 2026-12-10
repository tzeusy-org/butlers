import { describe, expect, it } from "vitest";

import {
  CATEGORICAL_TOKEN_COUNT,
  VISUAL_TOKEN_ROLE_REGISTRY,
  categoricalColor,
  labelFillColors,
  categoricalHueVar,
  ownerCustomColor,
  stateColorVar,
  stateTextColorVar,
} from "./visual-token-roles";
import { chartSeriesColor } from "./chart-colors";
import type { StateColorRole, StateTextColorRole } from "./visual-token-roles";

const STATE_ROLES: readonly StateColorRole[] = [
  "healthy",
  "ok",
  "degraded",
  "error",
  "waiting",
  "unidentified",
  "duplicate-candidate",
  "stale",
  "archived",
];

const STATE_TEXT_ROLES: readonly StateTextColorRole[] = [
  "ok",
  "degraded",
  "error",
  "waiting",
];

function tokenName(cssVariable: string): string {
  const match = cssVariable.match(/^var\((--[a-z0-9-]+)\)$/);
  if (!match) throw new Error(`Unexpected CSS variable: ${cssVariable}`);
  return match[1];
}

describe("semantic visual role registry", () => {
  it("declares expected token counts and owner-custom-color shape", () => {
    expect(VISUAL_TOKEN_ROLE_REGISTRY["butler-identity"]).toMatchObject({
      slotCount: 12,
    });
    expect(VISUAL_TOKEN_ROLE_REGISTRY["butler-identity"]).not.toHaveProperty(
      "tokens",
    );
    expect(VISUAL_TOKEN_ROLE_REGISTRY["butler-identity"]).not.toHaveProperty(
      "values",
    );
    expect(VISUAL_TOKEN_ROLE_REGISTRY["local-category"].tokens).toHaveLength(
      12,
    );
    expect(VISUAL_TOKEN_ROLE_REGISTRY["chart-series"].tokens).toHaveLength(5);
    expect(VISUAL_TOKEN_ROLE_REGISTRY["owner-custom-color"]).toMatchObject({
      acceptedHexLengths: [3, 4, 6, 8],
      normalization: "opaque RGB",
      foregrounds: [
        "--label-fill-foreground-on-light",
        "--label-fill-foreground-on-dark",
      ],
    });
  });

  it("covers every state resolver output in the executable registry", () => {
    const resolverTokens = new Set([
      ...STATE_ROLES.map((role) => tokenName(stateColorVar(role))),
      ...STATE_TEXT_ROLES.map((role) => tokenName(stateTextColorVar(role))),
    ]);

    expect(new Set(VISUAL_TOKEN_ROLE_REGISTRY.state.tokens)).toEqual(resolverTokens);
  });

  it("keeps state text mappings registered and off unsafe light-theme fill tokens", () => {
    for (const role of STATE_TEXT_ROLES) {
      expect(stateTextColorVar(role)).toBe(
        VISUAL_TOKEN_ROLE_REGISTRY.state.textValues[role],
      );
      expect(VISUAL_TOKEN_ROLE_REGISTRY.state.tokens).toContain(
        tokenName(stateTextColorVar(role)),
      );
    }
    expect(stateTextColorVar("degraded")).toBe("var(--amber-text)");
    expect(stateTextColorVar("error")).toBe("var(--red-text)");
    expect(stateTextColorVar("degraded")).not.toBe(stateColorVar("degraded"));
    expect(stateTextColorVar("error")).not.toBe(stateColorVar("error"));

    const textValues = VISUAL_TOKEN_ROLE_REGISTRY.state
      .textValues as Record<StateTextColorRole, string>;
    const originalErrorText = textValues.error;
    textValues.error = "var(--dim)";
    try {
      expect(stateTextColorVar("error")).toBe("var(--dim)");
    } finally {
      textValues.error = originalErrorText;
    }
  });

  it("keeps categorical and chart helpers aligned with registry sets", () => {
    const localCategoryTokens = new Set(
      VISUAL_TOKEN_ROLE_REGISTRY["local-category"].tokens,
    );
    const chartSeriesTokens = new Set(
      VISUAL_TOKEN_ROLE_REGISTRY["chart-series"].tokens,
    );

    expect(
      new Set(
        Array.from({ length: localCategoryTokens.size }, (_, index) =>
          tokenName(categoricalColor(index)),
        ),
      ),
    ).toEqual(localCategoryTokens);
    expect(
      new Set(
        Array.from({ length: chartSeriesTokens.size }, (_, index) =>
          tokenName(chartSeriesColor(index)),
        ),
      ),
    ).toEqual(chartSeriesTokens);
  });

  it("derives helper slot selection from the executable registry", () => {
    const localCategoryTokens = VISUAL_TOKEN_ROLE_REGISTRY[
      "local-category"
    ].tokens as unknown as string[];
    const localCategoryValues = VISUAL_TOKEN_ROLE_REGISTRY[
      "local-category"
    ].values as unknown as string[];
    const chartSeriesTokens = VISUAL_TOKEN_ROLE_REGISTRY["chart-series"]
      .tokens as unknown as string[];
    const chartSeriesValues = VISUAL_TOKEN_ROLE_REGISTRY["chart-series"]
      .values as unknown as string[];
    localCategoryTokens.push("--categorical-13");
    localCategoryValues.push("var(--categorical-13)");
    chartSeriesTokens.push("--chart-6");
    chartSeriesValues.push("var(--chart-6)");

    try {
      expect(categoricalColor(localCategoryTokens.length - 1)).toBe(
        "var(--categorical-13)",
      );
      expect(chartSeriesColor(chartSeriesTokens.length - 1)).toBe(
        "var(--chart-6)",
      );
    } finally {
      localCategoryTokens.pop();
      localCategoryValues.pop();
      chartSeriesTokens.pop();
      chartSeriesValues.pop();
    }
  });

  it("keeps typed helpers in their declared namespaces", () => {
    expect(categoricalHueVar("family")).toMatch(/^var\(--categorical-\d+\)$/);
    expect(categoricalColor(11)).toBe("var(--categorical-12)");
    expect(stateColorVar("healthy")).toBe("var(--green)");
    expect(ownerCustomColor("#1a73e8")).toBe("#1a73e8");
    expect(ownerCustomColor("bg-blue-500")).toBeUndefined();
    expect(ownerCustomColor("var(--categorical-1)")).toBeUndefined();
    expect(CATEGORICAL_TOKEN_COUNT).toBe(12);
  });

  it.each([
    ["#123", "#112233"],
    ["#1234", "#112233"],
    ["#123456", "#123456"],
    ["#12345678", "#123456"],
  ])(
    "normalizes valid owner custom CSS hex colors with length %s",
    (color, expected) => {
      expect(ownerCustomColor(color)).toBe(expected);
    },
  );

  it.each(["#12345", "#1234567"])(
    "rejects owner custom hex colors with unsupported CSS length %s",
    (color) => {
      expect(ownerCustomColor(color)).toBeUndefined();
    },
  );

  it.each([
    ["#000", "#000000", "var(--label-fill-foreground-on-dark)"],
    ["#0000", "#000000", "var(--label-fill-foreground-on-dark)"],
    ["#767676", "#767676", "var(--label-fill-foreground-on-light)"],
    ["#777777", "#777777", "var(--label-fill-foreground-on-light)"],
    ["#787878", "#787878", "var(--label-fill-foreground-on-light)"],
    ["#ffffff", "#ffffff", "var(--label-fill-foreground-on-light)"],
    ["#ffffffff", "#ffffff", "var(--label-fill-foreground-on-light)"],
  ])(
    "selects an AA foreground for valid owner hex %s",
    (input, backgroundColor, color) => {
      expect(labelFillColors("Owner", input)).toEqual({ backgroundColor, color });
    },
  );

  it("uses the categorical fill foreground when owner input is unsupported", () => {
    expect(labelFillColors("Family", "#12345")).toEqual({
      backgroundColor: categoricalHueVar("Family"),
      color: "var(--categorical-fill-foreground)",
    });
  });
});
