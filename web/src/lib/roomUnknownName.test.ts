import { describe, expect, it } from "vitest";
import type { RoomMembers } from "./roomMembers";
import { renameOpening, unknownOpeningName } from "./roomUnknownName";

const agent = (key: string, name: string, harness: string, isDefault = false) => ({
  key,
  name,
  harness,
  status: "idle" as const,
  isDefault,
  addedByName: null,
  removable: !isDefault,
  canHandOff: false,
  handedOff: false,
});
const room: RoomMembers = {
  people: [
    { id: "leila@example.test", name: "Leila Arden", role: "owner" },
    { id: "theo@example.test", name: "theo@example.test", role: "member" },
  ],
  agents: [
    agent("codex", "Codex", "codex-native", true),
    agent("opencode", "OpenCode", "opencode-native"),
    agent("menu-finisher", "Claude Code · Menu finisher", "claude-native"),
  ],
  zof: true,
  addable: [],
};

// The same cases as the server's test, so both sides hold and pass the same messages.
describe("unknownOpeningName", () => {
  it.each([
    ["@Open fix the menu", "Open", "OpenCode"],
    ["  @open, fix the menu", "open", "OpenCode"],
    ["@Codx: review", "Codx", "Codex"],
    ["@Menue go", "Menue", "Claude Code · Menu finisher"],
    ["@Leyla can you look?", "Leyla", "Leila Arden"],
    ["@nobody", "nobody", null],
    ["@Open.", "Open", "OpenCode"],
    ["@Open\nfix the menu", "Open", "OpenCode"],
  ])("holds %j", (text, name, closest) => {
    expect(unknownOpeningName(text, room)).toEqual({ name, closest });
  });

  it.each([
    "@Codex go",
    "@Menu finisher, go",
    "@Zof, check this",
    "@Goose go",
    "@Leila can you look?",
    "@Leila Arden look",
    "@theo look",
    "fix the menu",
    "mail leila@example.test about it",
    "ask @Open about it",
    "leila@example.test wrote this",
    "@app.route('/menu') returns 500",
    "@types/node is missing",
    "why is @media ignored?",
    "@property\ndef total(self): ...",
    "@Override\n  public void run() {}",
    "@a\n@b\ndef f(): ...",
    "@",
    "@ home",
    "",
  ])("lets %j through", (text) => {
    expect(unknownOpeningName(text, room)).toBeNull();
  });
});

it("puts the right name in place of the typed one", () => {
  expect(renameOpening("@Open fix the menu", "OpenCode")).toBe("@OpenCode, fix the menu");
  expect(renameOpening("@Open, fix", "OpenCode")).toBe("@OpenCode, fix");
});
