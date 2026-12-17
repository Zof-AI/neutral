import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as DictationActivity from "@/lib/dictationActivity";
import { writeMascotSound } from "@/lib/mascotSoundPreference";
import type * as ZipSound from "./zipSound";

let playZipCue: typeof ZipSound.playZipCue;
let markDictating: typeof DictationActivity.markDictating;
let speakingId: string | null;
let now: number;
let notes: number;
let state: AudioContextState;
let resume: () => Promise<void>;

vi.mock("@/lib/readAloud", () => ({ getSpeakingId: () => speakingId }));

beforeEach(async () => {
  vi.resetModules();
  localStorage.clear();
  speakingId = null;
  now = 10_000;
  notes = 0;
  state = "running";
  resume = () => Promise.resolve();
  vi.spyOn(performance, "now").mockImplementation(() => now);
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
  const param = {
    setValueAtTime: vi.fn(),
    linearRampToValueAtTime: vi.fn(),
    exponentialRampToValueAtTime: vi.fn(),
  };
  vi.stubGlobal(
    "AudioContext",
    class {
      currentTime = 0;
      destination = {};
      get state() {
        return state;
      }
      resume = () => resume();
      createGain = () => ({ gain: param, connect: (to: unknown) => to });
      createOscillator = () => ({
        frequency: { value: 0 },
        connect: (to: unknown) => to,
        start: () => (notes += 1),
        stop: vi.fn(),
      });
    },
  );
  // Fresh modules for each test, so both must come from the same load.
  ({ playZipCue } = await import("./zipSound"));
  ({ markDictating } = await import("@/lib/dictationActivity"));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("playZipCue", () => {
  it("is on by default and silent once turned off", () => {
    expect(playZipCue("passed")).toBe(true);
    expect(notes).toBe(3);
    writeMascotSound(false);
    expect(playZipCue("wake")).toBe(false);
  });

  it("doesn't repeat the same sound within a few seconds", () => {
    expect(playZipCue("tap")).toBe(true);
    now += 3000;
    expect(playZipCue("tap")).toBe(false);
    expect(playZipCue("wake")).toBe(true);
    now += 1500;
    expect(playZipCue("tap")).toBe(true);
  });

  it("stays quiet over dictation and read-aloud, and when the window isn't focused", () => {
    const stop = markDictating();
    expect(playZipCue("hello")).toBe(false);
    stop();
    speakingId = "reply";
    expect(playZipCue("hello")).toBe(false);
    speakingId = null;
    vi.mocked(document.hasFocus).mockReturnValue(false);
    expect(playZipCue("hello")).toBe(false);
    vi.mocked(document.hasFocus).mockReturnValue(true);
    expect(playZipCue("hello")).toBe(true);
  });

  it("drops a sound the browser held back instead of playing it late", async () => {
    state = "suspended";
    let allow = () => {};
    resume = () =>
      new Promise((resolve) => {
        allow = resolve;
      });
    playZipCue("hello");
    now += 500;
    allow();
    await Promise.resolve();
    await Promise.resolve();
    expect(notes).toBe(0);
  });

  it("swallows a refusal", async () => {
    state = "suspended";
    resume = () => Promise.reject(new Error("not allowed"));
    expect(() => playZipCue("hello")).not.toThrow();
    await Promise.resolve();
    expect(notes).toBe(0);
  });

  it("plays only the short version under reduced motion", () => {
    vi.stubGlobal("matchMedia", () => ({ matches: true }));
    playZipCue("passed");
    expect(notes).toBe(2);
  });
});
