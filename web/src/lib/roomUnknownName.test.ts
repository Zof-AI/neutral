import { describe, expect, it } from "vitest";
import type { RoomMembers } from "./roomMembers";
import { unknownOpeningName } from "./roomUnknownName";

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
    { id: "u3", name: "Dr. Lee", role: "member" },
    { id: "u4", name: "Vale, Noor", role: "member" },
    { id: "u5", name: "小明", role: "member" },
  ],
  agents: [
    agent("codex", "Codex", "codex-native", true),
    agent("opencode", "OpenCode", "opencode-native"),
    agent("menu-finisher", "Claude Code · Menu finisher", "claude-native"),
    agent("pi", "Pi", "pi-native"),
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
    // A named agent never answers to its kind's own tag, so this reaches nobody.
    ["@Claude fix the menu", "Claude", "Claude Code · Menu finisher"],
    ["@Codex修复菜单", "Codex修复菜单", "Codex"],
    ["@Codex-fix the menu", "Codex-fix", "Codex"],
    // "Pi" isn't close just because the word starts with it.
    ["@Pipeline is red", "Pipeline", null],
  ])("holds %j", (text, name, closest) => {
    const held = unknownOpeningName(text, room);
    expect(held?.name).toBe(name);
    expect(held?.closest?.name ?? null).toBe(closest);
  });

  it.each([
    "@Codex go",
    "@Menu finisher, go",
    "@Zof, check this",
    "@Goose go",
    "@Leila can you look?",
    "@Leila Arden look",
    "@theo look",
    "@Dr. Lee look",
    "@Vale, Noor look",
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

// What "Send to" sends: the right name, and every word of the person's message.
it.each([
  ["@Open fix the menu", "@OpenCode, fix the menu"],
  ["@Open, fix", "@OpenCode, fix"],
  ["@Open", "@OpenCode"],
  ["@Open\n- one\n- two", "@OpenCode\n- one\n- two"],
  // Written without a space, as Chinese and Japanese are.
  ["@Codex修复菜单", "@Codex, 修复菜单"],
  ["@小明修复菜单", "@小明, 修复菜单"],
  ["@Codex-fix the menu", "@Codex, fix the menu"],
  // The rest of the name they meant goes with it, but not a word that only looks like it.
  ["@Claude Code fix the menu", "@Claude Code · Menu finisher, fix the menu"],
  ["@Claude code the menu", "@Claude Code · Menu finisher, code the menu"],
  ["@Leyla Arden look", "@Leila Arden, look"],
  ["@Menue add a drink", "@Claude Code · Menu finisher, add a drink"],
])("turns %j into %j", (text, sent) => {
  expect(unknownOpeningName(text, room)?.closest?.text).toBe(sent);
});
