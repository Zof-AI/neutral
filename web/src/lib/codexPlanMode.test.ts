import { describe, expect, it } from "vitest";
import { codexPlanModeFromSession } from "./codexPlanMode";

const CHOSEN = "zof_neutral.codex_native.collaboration_mode";
const REPORTED = "zof_neutral.codex_native.reported_collaboration_mode";

describe("codexPlanModeFromSession", () => {
  it.each([
    [{ [CHOSEN]: "plan" }, true],
    [{ [CHOSEN]: "plan", [REPORTED]: "default" }, false],
    [{ [REPORTED]: "plan" }, true],
    [{}, false],
  ])("reads %o as %s", (labels, plan) => {
    const session = { labels: { "zof_neutral.wrapper": "codex-native-ui", ...labels } };
    expect(codexPlanModeFromSession(session)).toBe(plan);
  });
});
