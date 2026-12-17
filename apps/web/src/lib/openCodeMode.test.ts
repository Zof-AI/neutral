import { describe, expect, it } from "vitest";
import { OPENCODE_NATIVE_MODE_LABEL_KEY, openCodeModeFromSession } from "@/lib/openCodeMode";
import { permissionChip, permissionChipKind } from "@/lib/permissionModeCycle";

const wrapper = { "zof_neutral.wrapper": "opencode-native-ui" };

describe("the mode an OpenCode chat shows", () => {
  it.each([
    ["a new chat", { [OPENCODE_NATIVE_MODE_LABEL_KEY]: "default" }, "Asks before edits"],
    ["one that runs without asking", { [OPENCODE_NATIVE_MODE_LABEL_KEY]: "skip" }, "Doesn’t ask"],
    ["one from before modes existed", {}, "Doesn’t ask"],
  ])("%s", (_, labels, label) => {
    const session = { labels: { ...wrapper, ...labels } };
    const kind = permissionChipKind(session as never);
    expect(kind).toBe("opencode");
    expect(permissionChip(kind!, "", openCodeModeFromSession(session)).label).toBe(label);
  });
});
