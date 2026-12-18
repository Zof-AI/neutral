import { describe, expect, it } from "vitest";
import { codexPlanModeFromSession, codexPlanReportedFromSession } from "./codexPlanMode";

const CHOSEN = "zof_neutral.codex_native.collaboration_mode";
const REPORTED = "zof_neutral.codex_native.reported_collaboration_mode";

describe("codexPlanModeFromSession", () => {
  it.each([
    [{ [CHOSEN]: "plan" }, true, false],
    [{ [CHOSEN]: "plan", [REPORTED]: "default" }, false, true],
    [{ [REPORTED]: "default" }, false, false],
    [{ [CHOSEN]: "plan", [REPORTED]: "plan" }, true, false],
    [{ [REPORTED]: "plan" }, true, true],
    [{}, false, false],
  ])("reads %o as %s, reported %s", (labels, plan, reported) => {
    const session = { labels: { "zof_neutral.wrapper": "codex-native-ui", ...labels } };
    expect(codexPlanModeFromSession(session)).toBe(plan);
    expect(codexPlanReportedFromSession(session)).toBe(reported);
  });
});
