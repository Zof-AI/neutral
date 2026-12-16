// Per-device spacing density. index.css reads `data-density` on the style root
// to retune the `--density-*` spacing tokens; comfortable keeps today's spacing.

import { getStyleRoot } from "./host";
import { createStoredChoicePreference } from "./storedChoicePreference";

export const DENSITY_CHOICES = ["compact", "comfortable", "spacious"] as const;
export type Density = (typeof DENSITY_CHOICES)[number];

export const DENSITY_DEFAULT: Density = "comfortable";
export const DENSITY_STORAGE_KEY = "zof-neutral:density";

export const DENSITY_LABELS: Record<Density, string> = {
  compact: "Compact",
  comfortable: "Comfortable",
  spacious: "Spacious",
};

const densityPreference = createStoredChoicePreference(
  DENSITY_STORAGE_KEY,
  DENSITY_CHOICES,
  DENSITY_DEFAULT,
);

export const readDensity = densityPreference.read;
export const useDensity = densityPreference.use;

/** Embedded, the scope root carries it so the tokens apply inside the app only. */
export function applyDensity(density: Density): void {
  getStyleRoot()?.setAttribute("data-density", density);
}

export function applyStoredDensity(): void {
  applyDensity(readDensity());
}

export function setDensity(density: Density): void {
  densityPreference.write(density);
  applyDensity(density);
}
