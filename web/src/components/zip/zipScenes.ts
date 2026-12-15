import { type ZipAction, zipActionPlan } from "./zipActions";

export const ZIP_SCENES = [
  "opening",
  "connecting",
  "failed",
  "new-chat",
  "back",
  "welcome",
  "checking",
  "passed",
  "not-passed",
  "connect",
  "listening",
  "waiting",
  "asleep",
  "empty",
  "not-found",
] as const;
export type ZipScene = (typeof ZIP_SCENES)[number];

/** Moments that mean something to the person. Nothing else makes a sound. */
export type ZipCue = "hello" | "passed" | "not-passed" | "attention" | "wake" | "tap";

interface ZipChoice {
  actions: readonly ZipAction[];
  weight?: number;
}

interface ZipSceneSpec {
  /** Kept up for as long as the scene lasts. */
  hold?: readonly ZipAction[];
  /** One of these on arriving. */
  enter?: readonly ZipChoice[];
  /** Only the day's first arrival plays `enter`. */
  enterOncePerDay?: boolean;
  /** One of these now and then. */
  idle?: readonly ZipChoice[];
  idleEverySeconds?: readonly [number, number];
  cue?: ZipCue;
}

const only = (...actions: ZipAction[]): ZipChoice => ({ actions });

export const ZIP_SCENE_SPECS: Record<ZipScene, ZipSceneSpec> = {
  opening: {
    enter: [only("look")],
    idle: [only("look"), only("wink")],
    idleEverySeconds: [1.5, 3],
  },
  connecting: { hold: ["scan"] },
  failed: { enter: [only("shrug")] },
  "new-chat": {
    enter: [only("wave"), only("wave", "wink")],
    enterOncePerDay: true,
    idle: [{ actions: ["look"], weight: 3 }, only("wink"), only("think")],
    idleEverySeconds: [12, 28],
    cue: "hello",
  },
  // Someone returned to a Zip that had fallen asleep.
  back: {
    enter: [only("wake")],
    idle: [{ actions: ["look"], weight: 3 }, only("wink"), only("think")],
    idleEverySeconds: [12, 28],
    cue: "wake",
  },
  welcome: { enter: [only("wave"), only("wave", "wink")], hold: ["point"], cue: "hello" },
  checking: { hold: ["scan"] },
  passed: {
    enter: [only("celebrate"), only("celebrate", "wink")],
    cue: "passed",
  },
  // Calm on purpose: this is somebody's work.
  "not-passed": { hold: ["point"], cue: "not-passed" },
  connect: { hold: ["point"], idle: [only("wink")], idleEverySeconds: [10, 20] },
  listening: { hold: ["listen"] },
  waiting: { enter: [only("surprised"), only("wave")], hold: ["point"], cue: "attention" },
  asleep: { hold: ["sleep"] },
  empty: { enter: [only("look")], idle: [only("look"), only("think")], idleEverySeconds: [10, 24] },
  "not-found": {
    enter: [only("shrug"), only("look")],
    idle: [only("look"), only("shrug"), only("think")],
    idleEverySeconds: [10, 24],
  },
};

const isBig = (choice: ZipChoice) => choice.actions.some((action) => zipActionPlan(action).big);
const sameChoice = (one: ZipChoice, other: ZipChoice) =>
  one.actions.join() === other.actions.join();

/** Picks what Zip does next in a scene, so it neither loops nor repeats a big move. */
export class ZipDirector {
  private last: ZipChoice | null = null;
  private readonly random: () => number;

  constructor(random: () => number = Math.random) {
    this.random = random;
  }

  pick(choices: readonly ZipChoice[]): readonly ZipAction[] | null {
    const last = this.last;
    const bigBefore = last?.actions.filter((action) => zipActionPlan(action).big) ?? [];
    let allowed = choices.filter(
      (choice) =>
        !choice.actions.some((action) => bigBefore.includes(action)) &&
        (choices.length === 1 || !last || !sameChoice(choice, last)),
    );
    if (allowed.length === 0) allowed = choices.filter((choice) => !isBig(choice));
    if (allowed.length === 0) return null;
    let at = this.random() * allowed.reduce((total, choice) => total + (choice.weight ?? 1), 0);
    const chosen = allowed.find((choice) => (at -= choice.weight ?? 1) < 0) ?? allowed.at(-1)!;
    this.last = chosen;
    return chosen.actions;
  }

  /** Milliseconds until the next idle moment. */
  wait([from, to]: readonly [number, number]): number {
    return (from + this.random() * (to - from)) * 1000;
  }
}
