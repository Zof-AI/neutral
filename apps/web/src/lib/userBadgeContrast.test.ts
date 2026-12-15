/// <reference types="node" />
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

import { contrastRatio, parseColor, type Rgb } from "./colorContrast";
import { PALETTES } from "./themePalette";
import {
  AVATAR_INITIALS_CLASS,
  AVATAR_TEXT_LIGHTNESS_THRESHOLD,
  userAvatarStyle,
  userColor,
} from "./userBadge";

// Relative to the vitest root (web/), as in zofNeutralTheme.test.ts.
const css = readFileSync("src/index.css", "utf8");

function declarations(selector: string): Record<string, string> {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const body = new RegExp(`(?:^|\\n)${escaped} \\{([^}]*)\\}`).exec(css)?.[1];
  expect(body, selector).toBeDefined();
  return Object.fromEntries(
    [...body!.matchAll(/(--[\w-]+):\s*([^;]+);/g)].map(([, name, value]) => [name, value.trim()]),
  );
}

/** OKLab lightness, the `l` the CSS relative colour reads. */
function oklabLightness([r, g, b]: Rgb): number {
  const lin = (c: number) => {
    const v = c / 255;
    return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  };
  const [lr, lg, lb] = [lin(r), lin(g), lin(b)];
  const l = Math.cbrt(0.4122214708 * lr + 0.5363329185 * lg + 0.0514459929 * lb);
  const m = Math.cbrt(0.2119034982 * lr + 0.6806995451 * lg + 0.1073969566 * lb);
  const s = Math.cbrt(0.0883024619 * lr + 0.2817188376 * lg + 0.6299787005 * lb);
  return 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s;
}

/** The text colour the CSS rule picks: black above the threshold, white below. */
function pickedText(background: Rgb): Rgb {
  return oklabLightness(background) > AVATAR_TEXT_LIGHTNESS_THRESHOLD ? [0, 0, 0] : [255, 255, 255];
}

describe("avatar initials contrast", () => {
  const charts = (selector: string) => {
    const d = declarations(selector);
    return ["--chart-1", "--chart-2", "--chart-3", "--chart-4"].map((t) => [t, d[t]!] as const);
  };
  const cases = [
    ...charts(":root").map(([t, v]) => [`light ${t}`, v] as const),
    ...charts(".dark").map(([t, v]) => [`dark ${t}`, v] as const),
    ...PALETTES.flatMap((p) =>
      (["light", "dark"] as const).map(
        (mode) => [`${p.id} ${mode} --brand-accent`, p.tokens[mode].brandAccent] as const,
      ),
    ),
  ];

  it.each(cases)("%s reaches AA", (_label, value) => {
    const background = parseColor(value).rgb;
    expect(contrastRatio(pickedText(background), background)).toBeGreaterThanOrEqual(4.5);
  });

  it("hands the avatar colour to CSS and keeps no inline text colour", () => {
    expect(userAvatarStyle("ada@example.com")).toEqual({
      backgroundColor: userColor("ada@example.com"),
      "--avatar-bg": userColor("ada@example.com"),
    });
    expect(AVATAR_INITIALS_CLASS).toBe("avatar-initials text-white");
  });

  it("picks black or white only where relative colours are supported", () => {
    const flat = css.replace(/\s+/g, " ");
    expect(flat).toContain(
      `@supports (color: oklch(from red l c h)) { .avatar-initials { color: oklch(from var(--avatar-bg) clamp(0, calc((${AVATAR_TEXT_LIGHTNESS_THRESHOLD} - l) * 1000), 1) 0 0); } }`,
    );
  });
});
