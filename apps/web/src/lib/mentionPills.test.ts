import { describe, expect, it } from "vitest";
import { mentionPillMarkdown, parseMentionPillTitle, roomTagMarkdown } from "./mentionPills";

const titleOf = (markdown: string) => /"([^"]*)"\)/.exec(markdown)?.[1];

describe("room tag pills", () => {
  it("round-trips a Zof chip and an agent chip through the link title", () => {
    const tags = {
      zof: true,
      native: true,
      agents: [
        { key: "codex", name: "Codex", harness: "codex-native", isDefault: true },
        { key: "odd", name: "Odd", harness: "odd!'()*~h" },
      ],
    };
    const zof = roomTagMarkdown("hi @zof", tags);
    expect(zof).toBe('hi [@zof](#mention "zof-neutral-mention:room:zof")');
    expect(parseMentionPillTitle(titleOf(zof))).toEqual({ kind: "room", zof: true });
    const agent = roomTagMarkdown("@Odd go", tags);
    expect(parseMentionPillTitle(titleOf(agent))).toEqual({
      kind: "room",
      zof: false,
      harness: "odd!'()*~h",
    });
  });
});

describe("session pills", () => {
  it("labels an attached session by its title alone, so it doesn't read as tagging an agent", () => {
    const pill = mentionPillMarkdown({
      kind: "session",
      id: "s_room",
      title: "Codex in Speaker identity room",
      isSubagent: false,
    });
    expect(pill).toBe(
      '[Codex in Speaker identity room](#mention "zof-neutral-mention:session:no:s_room")',
    );
  });

  it("keeps the @ on a subagent, which the agent can message", () => {
    const pill = mentionPillMarkdown({
      kind: "session",
      id: "s_c",
      title: "auth",
      isSubagent: true,
    });
    expect(pill).toBe('[@auth](#mention "zof-neutral-mention:session:yes:s_c")');
  });
});
