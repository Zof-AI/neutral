import { describe, expect, it } from "vitest";
import { activityDetail, activitySentence, parseRoomActivity } from "./roomActivity";

const agent = (name: string) => ({ key: name.toLowerCase(), name, harness: "codex-native" });
const parse = (entry: Record<string, unknown>) =>
  parseRoomActivity({ entries: [{ id: "e1", at: 1_797_000_000, ...entry }] })!.entries[0]!;

describe("activitySentence", () => {
  it.each([
    [
      { kind: "changed", person: "Theo", agents: [agent("Codex")], files: [{ path: "a.ts" }] },
      "Codex changed 1 file",
      "Added by Theo",
    ],
    [
      { kind: "conflict", agents: [agent("Claude Code"), agent("Codex")] },
      "Claude Code and Codex changed the same lines",
      null,
    ],
    [{ kind: "conflict_cleared" }, "The agents' changes no longer conflict", null],
    [
      {
        kind: "landed",
        person: "Leila",
        agents: [agent("Claude Code"), agent("Codex")],
        branch: "main",
        commit: "abc123",
      },
      "Leila landed the work of Claude Code and Codex",
      "on main · abc123",
    ],
    [{ kind: "land_stopped" }, "Land didn't finish. Zof said why in the chat.", null],
    [
      { kind: "handed_off", person: "Leila", agents: [agent("Claude Code"), agent("Codex")] },
      "Leila handed Claude Code's work to Codex",
      null,
    ],
    [
      {
        kind: "undone",
        person: "Theo",
        agents: [agent("Codex")],
        files: [{ path: "a.ts" }],
        more_files: 4,
      },
      "Theo undid Codex's changes to 5 files",
      null,
    ],
  ])("words %o", (raw, sentence, detail) => {
    const entry = parse(raw);
    expect([activitySentence(entry), activityDetail(entry)]).toEqual([sentence, detail]);
  });
});

it("leaves out a kind it can't word, and refuses an answer it can't read", () => {
  expect(
    parseRoomActivity({ entries: [{ id: "e1", at: 1, kind: "new_kind" }], next: "c" }),
  ).toEqual({ entries: [], next: "c" });
  expect(parseRoomActivity({})).toBeNull();
});
