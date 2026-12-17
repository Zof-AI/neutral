import { isDictating } from "@/lib/dictationActivity";
import { readMascotSound } from "@/lib/mascotSoundPreference";
import { getSpeakingId } from "@/lib/readAloud";
import type { ZipCue } from "./zipScenes";

/** Notes in hertz, quiet and short. The first two alone are the short version. */
const CUE_NOTES: Record<ZipCue, readonly number[]> = {
  hello: [523, 784],
  passed: [523, 659, 784],
  "not-passed": [440, 392],
  attention: [659, 880, 659],
  wake: [392, 587],
  tap: [880],
};

const NOTE_GAP_S = 0.115;
const NOTE_LENGTH_S = 0.3;
const SAME_CUE_MS = 4000;
const LATEST_START_MS = 150;
/** About as loud as a system notification. */
export const ZIP_VOLUME = 0.06;

let context: AudioContext | null = null;
let volume = ZIP_VOLUME;
const lastPlayed = new Map<ZipCue, number>();

export function setZipVolume(level: number): void {
  volume = level;
}

/** Only the focused window speaks, which is also what keeps several open tabs to one sound. */
function mayPlay(): boolean {
  return (
    readMascotSound() &&
    // Never over the person talking, or a reply being read to them.
    !isDictating() &&
    getSpeakingId() === null &&
    typeof AudioContext !== "undefined" &&
    document.visibilityState === "visible" &&
    document.hasFocus() &&
    // Before the first click or key press browsers refuse sound and log a warning.
    navigator.userActivation?.hasBeenActive !== false
  );
}

/** Plays a cue now or not at all; nothing is saved up for later. Returns whether it was asked for. */
export function playZipCue(cue: ZipCue): boolean {
  const now = performance.now();
  const previous = lastPlayed.get(cue);
  if (!mayPlay() || (previous !== undefined && now - previous < SAME_CUE_MS)) return false;
  lastPlayed.set(cue, now);
  try {
    context ??= new AudioContext();
    const audio = context;
    const short = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const notes = short ? CUE_NOTES[cue].slice(0, 2) : CUE_NOTES[cue];
    if (audio.state === "running") {
      playNotes(audio, notes);
    } else {
      audio.resume().then(
        () => {
          if (performance.now() - now < LATEST_START_MS) playNotes(audio, notes);
        },
        () => undefined,
      );
    }
  } catch {
    // No sound device, or the browser refused: what the sound said is on screen too.
  }
  return true;
}

function playNotes(audio: AudioContext, notes: readonly number[]): void {
  notes.forEach((frequency, index) => {
    const start = audio.currentTime + index * NOTE_GAP_S;
    const note = audio.createOscillator();
    const level = audio.createGain();
    note.frequency.value = frequency;
    level.gain.setValueAtTime(0, start);
    level.gain.linearRampToValueAtTime(volume, start + 0.025);
    level.gain.exponentialRampToValueAtTime(0.0001, start + NOTE_LENGTH_S);
    note.connect(level).connect(audio.destination);
    note.start(start);
    note.stop(start + NOTE_LENGTH_S + 0.02);
  });
}
