// Per-device choice of whether the mascot makes its few quiet sounds. On unless turned off.

import { createStoredChoicePreference } from "./storedChoicePreference";

export const MASCOT_SOUND_STORAGE_KEY = "zof-neutral:mascot-sound";

export const DEFAULT_MASCOT_SOUND = true;

const preference = createStoredChoicePreference(
  MASCOT_SOUND_STORAGE_KEY,
  ["false", "true"],
  DEFAULT_MASCOT_SOUND ? "true" : "false",
);

export function readMascotSound(): boolean {
  return preference.read() === "true";
}

export function writeMascotSound(on: boolean): void {
  preference.write(on ? "true" : "false");
}

/** Re-read after a same-tab write that bypassed `writeMascotSound` (settings import). */
export const notifyMascotSoundChanged = preference.notifyChanged;

export function useMascotSound(): boolean {
  return preference.use() === "true";
}
