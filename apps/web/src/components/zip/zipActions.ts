export const ZIP_ACTIONS = [
  "look",
  "wave",
  "scan",
  "think",
  "celebrate",
  "wink",
  "point",
  "listen",
  "surprised",
  "shrug",
  "sleep",
  "wake",
] as const;
export type ZipAction = (typeof ZIP_ACTIONS)[number];

export type ZipPart =
  "bot" | "head" | "body" | "gaze" | "eyes" | "eyeRight" | "beam" | "handLeft" | "handRight";

/** One part's motion. A pose is taken and later let go; a loop repeats while the action lasts. */
export interface ZipMove {
  part: ZipPart;
  kind: "once" | "pose" | "loop";
  frames: Keyframe[];
  ms?: number;
}

export interface ZipActionPlan {
  ms: number;
  /** Too noticeable to repeat straight away. */
  big?: boolean;
  sparks?: boolean;
  moves: ZipMove[];
}

const turns = (...values: string[]): Keyframe[] => values.map((transform) => ({ transform }));
const REST = "none";

// Every part fills the same square, so a translate of 1% is 1% of Zip's size.
const PLANS: Record<Exclude<ZipAction, "point">, ZipActionPlan> = {
  look: {
    ms: 2600,
    moves: [
      {
        part: "gaze",
        kind: "once",
        frames: [
          { transform: REST },
          { transform: "translate(-7%, 0.8%)", offset: 0.16 },
          { transform: "translate(-7%, 0.8%)", offset: 0.42 },
          { transform: "translate(7%, -0.8%)", offset: 0.6 },
          { transform: "translate(7%, -0.8%)", offset: 0.86 },
          { transform: REST },
        ],
      },
      {
        part: "head",
        kind: "once",
        frames: [
          { transform: REST },
          { transform: "rotate(-3deg)", offset: 0.24 },
          { transform: "rotate(-3deg)", offset: 0.42 },
          { transform: "rotate(3deg)", offset: 0.68 },
          { transform: "rotate(3deg)", offset: 0.86 },
          { transform: REST },
        ],
      },
    ],
  },
  wave: {
    ms: 1700,
    big: true,
    moves: [
      {
        part: "handRight",
        kind: "once",
        frames: turns(
          REST,
          "translate(5%, -3%) rotate(28deg)",
          "translate(5%, -3%) rotate(-6deg)",
          "translate(5%, -3%) rotate(32deg)",
          "translate(5%, -3%) rotate(-5deg)",
          "translate(3%, -2%) rotate(24deg)",
          REST,
        ),
      },
      {
        part: "head",
        kind: "once",
        frames: turns(REST, "rotate(-4deg)", "rotate(-4deg)", "rotate(-3deg)", REST),
      },
    ],
  },
  scan: {
    ms: 2400,
    moves: [
      { part: "eyes", kind: "pose", frames: turns(REST, "scaleY(0.58)") },
      { part: "beam", kind: "pose", frames: [{ opacity: 0 }, { opacity: 0.9 }] },
      {
        part: "beam",
        kind: "loop",
        ms: 2400,
        frames: turns("translateX(-25%)", "translateX(25%)", "translateX(-25%)"),
      },
      {
        part: "gaze",
        kind: "loop",
        ms: 2400,
        frames: turns("translate(-8%, 0.9%)", "translate(8%, -0.9%)", "translate(-8%, 0.9%)"),
      },
      {
        part: "head",
        kind: "loop",
        ms: 2400,
        frames: turns("rotate(-2deg)", "rotate(2deg)", "rotate(-2deg)"),
      },
    ],
  },
  think: {
    ms: 2800,
    moves: [
      {
        part: "handRight",
        kind: "pose",
        frames: turns(REST, "translate(-13%, -4%) rotate(-48deg)"),
      },
      { part: "head", kind: "pose", frames: turns(REST, "rotate(-5deg)") },
      { part: "gaze", kind: "pose", frames: turns(REST, "translate(6%, -2.6%)") },
      { part: "eyes", kind: "pose", frames: turns(REST, "scaleY(0.82)") },
      {
        part: "handRight",
        kind: "loop",
        ms: 1400,
        frames: turns(REST, "translateY(-1.2%)", REST),
      },
    ],
  },
  celebrate: {
    ms: 1500,
    big: true,
    sparks: true,
    moves: [
      {
        part: "bot",
        kind: "once",
        ms: 800,
        frames: turns(
          REST,
          "translateY(3%) scale(1.03, 0.94)",
          "translateY(-8%) rotate(-5deg)",
          "translateY(1%) scale(1.01, 0.98)",
          REST,
        ),
      },
      {
        part: "handRight",
        kind: "once",
        frames: turns(
          REST,
          "translate(8%, -9%) rotate(24deg)",
          "translate(8%, -7%) rotate(2deg)",
          "translate(8%, -9%) rotate(24deg)",
          REST,
        ),
      },
      {
        part: "handLeft",
        kind: "once",
        frames: turns(
          REST,
          "translate(-10%, -9%) rotate(128deg)",
          "translate(-10%, -7%) rotate(150deg)",
          "translate(-10%, -9%) rotate(128deg)",
          REST,
        ),
      },
      {
        part: "eyes",
        kind: "once",
        frames: turns(REST, "scale(1.14, 0.5)", "scale(1.14, 0.5)", "scale(1.14, 0.5)", REST),
      },
    ],
  },
  wink: {
    ms: 560,
    moves: [
      {
        part: "eyeRight",
        kind: "once",
        frames: turns(REST, "scaleY(0.09)", "scaleY(0.09)", REST),
      },
      { part: "head", kind: "once", frames: turns(REST, "rotate(3deg)", "rotate(3deg)", REST) },
    ],
  },
  listen: {
    ms: 2600,
    moves: [
      { part: "head", kind: "pose", frames: turns(REST, "rotate(6deg)") },
      {
        part: "handRight",
        kind: "pose",
        frames: turns(REST, "translate(10%, -13%) rotate(-28deg)"),
      },
      {
        part: "eyes",
        kind: "loop",
        ms: 1600,
        frames: turns(REST, "scale(1.08, 1.1)", REST),
      },
    ],
  },
  surprised: {
    ms: 1100,
    big: true,
    moves: [
      {
        part: "bot",
        kind: "once",
        frames: turns(REST, "translateY(-6%)", "translateY(-5%)", REST),
      },
      {
        part: "eyes",
        kind: "once",
        frames: turns(REST, "scale(1.2, 1.18)", "scale(1.2, 1.18)", REST),
      },
      {
        part: "handRight",
        kind: "once",
        frames: turns(
          REST,
          "translate(7%, -5%) rotate(18deg)",
          "translate(7%, -5%) rotate(14deg)",
          REST,
        ),
      },
      {
        part: "handLeft",
        kind: "once",
        frames: turns(
          REST,
          "translate(-8%, -5%) rotate(75deg)",
          "translate(-8%, -5%) rotate(70deg)",
          REST,
        ),
      },
    ],
  },
  shrug: {
    ms: 1800,
    big: true,
    moves: [
      {
        part: "handLeft",
        kind: "once",
        frames: turns(
          REST,
          "translate(-8%, -7%) rotate(84deg)",
          "translate(-8%, -7%) rotate(84deg)",
          REST,
        ),
      },
      {
        part: "handRight",
        kind: "once",
        frames: turns(
          REST,
          "translate(8%, -1%) rotate(40deg)",
          "translate(8%, -1%) rotate(40deg)",
          REST,
        ),
      },
      {
        part: "head",
        kind: "once",
        frames: turns(REST, "translateY(1.6%) rotate(5deg)", "translateY(1.6%) rotate(5deg)", REST),
      },
      {
        part: "body",
        kind: "once",
        frames: turns(REST, "translateY(-2%)", "translateY(-2%)", REST),
      },
    ],
  },
  sleep: {
    ms: 4000,
    moves: [
      { part: "bot", kind: "pose", frames: turns(REST, "translateY(4%) rotate(4deg)") },
      { part: "head", kind: "pose", frames: turns(REST, "translate(0.5%, 2.5%) rotate(5deg)") },
      { part: "handRight", kind: "pose", frames: turns(REST, "translate(1%, 2%) rotate(118deg)") },
      {
        part: "eyes",
        kind: "pose",
        frames: [
          { transform: REST, opacity: 1 },
          { transform: "scale(1.1, 0.08)", opacity: 0.75 },
        ],
      },
      {
        part: "head",
        kind: "loop",
        ms: 4000,
        frames: turns(REST, "translateY(-1.2%)", REST),
      },
    ],
  },
  wake: {
    ms: 1100,
    big: true,
    moves: [
      {
        part: "eyes",
        kind: "once",
        frames: turns("scaleY(0.08)", "scaleY(0.4)", "scaleY(0.08)", "scale(1.1, 1.14)", REST),
      },
      {
        part: "bot",
        kind: "once",
        frames: turns(
          "translateY(4%) rotate(4deg)",
          "translateY(3%) scale(1.02, 0.95)",
          "translateY(-5%) rotate(-3deg)",
          REST,
        ),
      },
    ],
  },
};

// Which way each mitten points in the artwork, in degrees clockwise from "right".
const RIGHT_HAND_ANGLE = -57;
const LEFT_HAND_ANGLE = 108;

function shortTurn(from: number, to: number): number {
  return ((((to - from + 180) % 360) + 360) % 360) - 180;
}

/** Points along `angle` (0 right, 90 down) with whichever hand is on that side. */
function pointPlan(angle: number): ZipActionPlan {
  const radians = (angle * Math.PI) / 180;
  const along = (distance: number) =>
    `translate(${(Math.cos(radians) * distance).toFixed(2)}%, ${(Math.sin(radians) * distance).toFixed(2)}%)`;
  const toTheRight = Math.cos(radians) >= 0;
  const part = toTheRight ? "handRight" : "handLeft";
  const turn = shortTurn(toTheRight ? RIGHT_HAND_ANGLE : LEFT_HAND_ANGLE, angle);
  const gazeX = Math.cos(radians) * 5;
  return {
    ms: 2600,
    moves: [
      {
        part,
        kind: "pose",
        frames: turns(REST, `${along(10)} rotate(${turn.toFixed(1)}deg)`),
      },
      { part, kind: "loop", ms: 1300, frames: turns(REST, along(2.5), REST) },
      {
        part: "gaze",
        kind: "pose",
        frames: turns(
          REST,
          `translate(${gazeX.toFixed(2)}%, ${(Math.sin(radians) * 2 - gazeX * 0.116).toFixed(2)}%)`,
        ),
      },
      { part: "head", kind: "pose", frames: turns(REST, `rotate(${toTheRight ? 3 : -3}deg)`) },
    ],
  };
}

export function zipActionPlan(action: ZipAction, angle = 0): ZipActionPlan {
  return action === "point" ? pointPlan(angle) : PLANS[action];
}
