/// <reference types="node" />
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

import { contrastRatio, parseColor } from "./colorContrast";
import { PALETTES } from "./themePalette";

// Relative to the vitest root (web/), as in index.css.test.ts.
const indexCssSource = readFileSync("src/index.css", "utf8");
const generatedPaletteCssSource = readFileSync("src/themePalettes.generated.css", "utf8");

const zofNeutral = PALETTES.find((palette) => palette.id === "zof-neutral")!;

const DEFAULT_SELECTORS = {
  light: ":root:not(.dark):not([data-theme])",
  dark: ".dark:not([data-theme])",
} as const;

/** Declarations of the first hand-written block whose selector is exactly `selector`. */
function declarations(source: string, selector: string): Record<string, string> {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const body = new RegExp(`(?:^|\\n)${escaped} \\{([^}]*)\\}`).exec(source)?.[1];
  expect(body, selector).toBeDefined();
  return Object.fromEntries(
    [...body!.matchAll(/(--[\w-]+):\s*([^;]+);/g)].map(([, name, value]) => [name, value.trim()]),
  );
}

describe("Zof Mono (zof-neutral) palette", () => {
  it("matches Zof Mono values", () => {
    expect(zofNeutral.tokens.dark).toMatchObject({
      background: "#141414",
      card: "#1b1b1b",
      cardSolid: "#1b1b1b",
      muted: "#222222",
      secondary: "#222222",
      accent: "#222222",
      popover: "#2a2a2a",
      foreground: "#f7f7f7",
      mutedForeground: "#c0c0c0",
      border: "#343434",
      borderStrong: "#4a4a4a",
      primary: "#ffffff",
      ring: "#ffffff",
    });
    expect(zofNeutral.tokens.light).toMatchObject({
      background: "#ffffff",
      card: "#f7f7f7",
      cardSolid: "#f7f7f7",
      muted: "#efefef",
      secondary: "#efefef",
      accent: "#efefef",
      popover: "#ffffff",
      foreground: "#0f0f0f",
      mutedForeground: "#4a4a4a",
      border: "#dcdcdc",
      borderStrong: "#a3a3a3",
      primary: "#0f0f0f",
      ring: "#0f0f0f",
    });
  });

  it("keeps the brand accent used for avatar colours", () => {
    expect(zofNeutral.tokens.light.brandAccent).toBe("#171717");
    expect(zofNeutral.tokens.dark.brandAccent).toBe("#fafafa");
  });
});

describe("default-only brand overrides", () => {
  const expected = {
    dark: {
      "--destructive": "#ff8a82",
      "--success": "#5cc78e",
      "--warning": "#e0b25a",
      "--foreground-tertiary": "#999999",
      "--primary-cta": "#ffffff",
    },
    light: {
      "--destructive": "#c23236",
      "--success": "#26744a",
      "--warning": "#8a6100",
      "--foreground-tertiary": "#676767",
      "--primary-cta": "#0f0f0f",
    },
  };

  it.each(["light", "dark"] as const)("sets the Zof Mono brand tokens in %s", (mode) => {
    expect(declarations(indexCssSource, DEFAULT_SELECTORS[mode])).toMatchObject(expected[mode]);
  });

  // Other palettes inherit these from :root/.dark, so those values must not move.
  it("leaves the shared :root and .dark values unchanged", () => {
    expect(declarations(indexCssSource, ":root")).toMatchObject({
      "--destructive": "#c8324c",
      "--success": "#2ea65c",
      "--warning": "#d4972a",
      "--foreground-tertiary": "#a1a1aa",
      "--primary-cta": "#171717",
    });
    expect(declarations(indexCssSource, ".dark")).toMatchObject({
      "--destructive": "#e65b77",
      "--success": "#2ea65c",
      "--warning": "#d4972a",
      "--foreground-tertiary": "rgb(245 245 244 / 24%)",
      "--primary-cta": "#fafafa",
    });
  });

  it("defines the Zof Mono motion tokens", () => {
    const theme = /@theme \{[^}]*\}/.exec(indexCssSource)?.[0].replace(/\s+/g, " ");
    for (const token of [
      "--duration-micro: 80ms",
      "--duration-quick: 150ms",
      "--duration-fast: 250ms",
      "--duration-medium: 350ms",
      "--ease-smooth-out: cubic-bezier(0.22, 1, 0.36, 1)",
    ]) {
      expect(theme).toContain(token);
    }
  });
});

describe("Zof Mono contrast", () => {
  it.each(["light", "dark"] as const)(
    "passes AA for every text tier on every %s surface",
    (mode) => {
      const tokens = zofNeutral.tokens[mode];
      const brand = declarations(indexCssSource, DEFAULT_SELECTORS[mode]);
      const text = {
        foreground: tokens.foreground,
        mutedForeground: tokens.mutedForeground,
        foregroundTertiary: brand["--foreground-tertiary"],
        success: brand["--success"],
        warning: brand["--warning"],
        destructive: brand["--destructive"],
      };
      const surfaces = {
        background: tokens.background,
        card: tokens.card,
        muted: tokens.muted,
        popover: tokens.popover,
      };
      for (const [textName, textColor] of Object.entries(text)) {
        for (const [surfaceName, surfaceColor] of Object.entries(surfaces)) {
          expect(
            contrastRatio(parseColor(textColor).rgb, parseColor(surfaceColor).rgb),
            `${mode} ${textName} on ${surfaceName}`,
          ).toBeGreaterThanOrEqual(4.5);
        }
      }
    },
  );

  it.each(["light", "dark"] as const)("passes AA for button labels in %s", (mode) => {
    const tokens = zofNeutral.tokens[mode];
    const brand = declarations(indexCssSource, DEFAULT_SELECTORS[mode]);
    const shared = declarations(indexCssSource, mode === "light" ? ":root" : ".dark");
    const ctaForeground = brand["--primary-cta-foreground"] ?? shared["--primary-cta-foreground"]!;
    const pairs = [
      ["primaryForeground on primary", tokens.primaryForeground, tokens.primary],
      ["primary-cta-foreground on primary-cta", ctaForeground, brand["--primary-cta"]!],
    ] as const;
    for (const [label, fg, bg] of pairs) {
      expect(
        contrastRatio(parseColor(fg).rgb, parseColor(bg).rgb),
        `${mode} ${label}`,
      ).toBeGreaterThanOrEqual(4.5);
    }
  });
});

describe("other palettes", () => {
  it("generate exactly the CSS they did before the reskin", () => {
    const blocks = [...generatedPaletteCssSource.matchAll(/[^{}]+\{[^{}]*\}/g)]
      .map(([block]) => block.trim())
      .filter((block) => !block.includes(":not([data-theme])"));
    expect(blocks.length).toBeGreaterThan(0);
    expect(blocks).toMatchSnapshot();
  });
});
