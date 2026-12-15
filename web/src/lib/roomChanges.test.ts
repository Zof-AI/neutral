import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "./identity";
import {
  changePeople,
  fetchRoomFileText,
  parseFilterValue,
  parseRoomChanges,
  filterValue,
  shortAgentName,
  shownFiles,
} from "./roomChanges";

const row = (key: string, change = "modified") => ({
  key,
  change,
  additions: 1,
  deletions: 0,
  version: `${key}-v`,
});
const changes = parseRoomChanges({
  authors: [
    { key: "claude", name: "Claude Code", harness: "claude-native", added_by: "u1", files: 2 },
    {
      key: "codex",
      name: "Codex",
      harness: "codex-native",
      added_by: "u2",
      added_by_name: "Theo Vale",
      files: 2,
    },
    { key: "api", name: "Codex · api", harness: "codex-native", added_by: "u2", files: 1 },
    { name: "no key" },
  ],
  files: [
    { path: "a.ts", authors: [row("claude"), row("codex", "deleted")] },
    { path: "b.ts", authors: [row("codex", "added")] },
    { path: "c.ts", authors: [row("api"), row("claude")] },
    { path: "nobody.ts", authors: [] },
  ],
  unavailable: [{ key: "cursor", name: "Cursor", reason: "Asleep." }],
  as_of: "2026-12-15T10:00:00Z",
})!;

afterEach(() => vi.restoreAllMocks());

describe("shownFiles", () => {
  const paths = (filter: Parameters<typeof shownFiles>[1]) =>
    shownFiles(changes, filter).map(({ path, shown, others }) => [path, shown.key, others]);

  it("shows everyone's files, each once, and who else changed it", () => {
    expect(paths({ kind: "everyone" })).toEqual([
      ["a.ts", "claude", ["codex"]],
      ["b.ts", "codex", []],
      ["c.ts", "api", ["claude"]],
    ]);
  });

  it("narrows to one agent, in its own version", () => {
    expect(paths({ kind: "agent", key: "codex" })).toEqual([
      ["a.ts", "codex", ["claude"]],
      ["b.ts", "codex", []],
    ]);
  });

  it("narrows to every agent a person added", () => {
    expect(paths({ kind: "person", id: "u2" }).map(([path, key]) => [path, key])).toEqual([
      ["a.ts", "codex"],
      ["b.ts", "codex"],
      ["c.ts", "api"],
    ]);
  });
});

it("shortens an agent's name for a narrow space", () => {
  expect(
    ["Claude Code", "Claude Code 2", "Claude Code · web", "Codex"].map(shortAgentName),
  ).toEqual(["Claude", "Claude 2", "web", "Codex"]);
});

it("lists each person once", () => {
  expect(changePeople(changes.authors)).toEqual([
    { id: "u1", name: "u1" },
    { id: "u2", name: "Theo Vale" },
  ]);
});

it("keeps a filter through its menu value", () => {
  for (const filter of [
    { kind: "everyone" },
    { kind: "agent", key: "codex" },
    { kind: "person", id: "theo:vale@example.test" },
  ] as const)
    expect(parseFilterValue(filterValue(filter))).toEqual(filter);
});

it("refuses an answer it can't read rather than showing no changes", () => {
  expect(parseRoomChanges({ authors: [] })).toBeNull();
  expect(parseRoomChanges(null)).toBeNull();
});

describe("fetchRoomFileText", () => {
  const answer = (before: unknown, after: unknown) =>
    vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(Response.json({ path: "a b.ts", author: "codex", before, after }));

  it("reads both sides of one agent's version; a missing side is null", async () => {
    const fetch = answer({ missing: true }, { text: "new\n" });
    expect(await fetchRoomFileText("r1", "codex", "a b.ts")).toEqual({
      before: null,
      after: "new\n",
    });
    expect(fetch.mock.calls[0]![0]).toBe("/v1/sessions/r1/changes/file?path=a+b.ts&author=codex");
  });

  it("says a binary file isn't shown", async () => {
    answer({ text: "" }, { text: null, binary: true });
    expect(await fetchRoomFileText("r1", "codex", "a b.ts")).toEqual({
      unavailable: "Binary file not shown",
    });
  });
});
