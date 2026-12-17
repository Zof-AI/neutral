import { describe, expect, it } from "vitest";
import { type ZipAction, zipActionPlan } from "./zipActions";
import { ZIP_SCENE_SPECS, ZIP_SCENES, ZipDirector } from "./zipScenes";

const big = (actions: readonly ZipAction[] | null) =>
  (actions ?? []).filter((action) => zipActionPlan(action).big);

describe("ZipDirector", () => {
  it("never repeats a big action straight away, in any scene", () => {
    let seed = 7;
    const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    for (const scene of ZIP_SCENES) {
      const director = new ZipDirector(random);
      const { enter = [], idle = [] } = ZIP_SCENE_SPECS[scene];
      let before = big(enter.length > 0 ? director.pick(enter) : null);
      for (let turn = 0; turn < 50 && idle.length > 0; turn += 1) {
        const now = big(director.pick(idle));
        expect(now.filter((action) => before.includes(action))).toEqual([]);
        before = now;
      }
    }
  });

  it("varies what it does in an idle scene", () => {
    const rolls = [0, 0.99, 0.5, 0.1, 0.7, 0.3];
    let turn = 0;
    const director = new ZipDirector(() => rolls[turn++ % rolls.length]!);
    const seen = new Set<string>();
    for (let pick = 0; pick < 12; pick += 1) {
      seen.add(director.pick(ZIP_SCENE_SPECS["new-chat"].idle!)!.join());
    }
    expect(seen.size).toBeGreaterThan(1);
  });

  it("does nothing when the only choice is the big action just played", () => {
    const director = new ZipDirector(() => 0);
    expect(director.pick([{ actions: ["celebrate"] }])).toEqual(["celebrate"]);
    expect(director.pick([{ actions: ["celebrate"] }])).toBeNull();
  });

  it("keeps a straight face about work that didn't pass", () => {
    const spec = ZIP_SCENE_SPECS["not-passed"];
    const shown = [spec.hold, ...(spec.enter ?? []), ...(spec.idle ?? [])].flat();
    expect(shown).toEqual(["point"]);
  });
});

it("says hello at most once a day", () => {
  for (const scene of ZIP_SCENES) {
    const spec = ZIP_SCENE_SPECS[scene];
    if (spec.cue === "hello") expect(spec.enterOncePerDay).toBe(true);
  }
});

describe("pointing", () => {
  it("uses the hand on the side it points to", () => {
    const hand = (angle: number) =>
      zipActionPlan("point", angle).moves.find((move) => move.part.startsWith("hand"))!.part;
    expect(hand(0)).toBe("handRight");
    expect(hand(180)).toBe("handLeft");
  });
});
