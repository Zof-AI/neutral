import { describe, expect, it } from "vitest";
import type { RoomChanges } from "./roomChanges";
import { presenceDecoration, roomPresence, shortAgentName } from "./roomPresence";

const author = (key: string, name: string, addedByName: string) => ({
  key,
  name,
  harness: "codex-native",
  addedBy: addedByName,
  addedByName,
  commit: null,
  canUndo: false,
  files: 1,
  more: 0,
});
const by = (...keys: string[]) =>
  keys.map((key) => ({
    key,
    change: "modified" as const,
    additions: 1,
    deletions: 0,
    version: key,
  }));
const changes: RoomChanges = {
  authors: [author("claude", "Claude Code", "Leila"), author("api", "Codex · api", "Theo")],
  files: [
    { path: "web/src/pay.ts", authors: by("claude", "api") },
    { path: "web/src/cart.ts", authors: by("api") },
    { path: "server/app.py", authors: by("claude") },
  ],
  unavailable: [],
  asOf: null,
};
const file = (path: string) => ({ path, kind: "file" });
const folder = (path: string, isExpanded = false) => ({ path, kind: "directory", isExpanded });

describe("roomPresence", () => {
  const presence = roomPresence(changes, "/work/shop", "/work/shop");

  it("names the agent in a file, and who added it on hover", () => {
    expect(presenceDecoration(presence, file("web/src/cart.ts"))).toEqual({
      text: "api",
      title: "Being changed by Codex · api (added by Theo)",
    });
    expect(presenceDecoration(presence, file("README.md"))).toBeNull();
  });

  it("warns where two agents change one file", () => {
    const mark = presenceDecoration(presence, file("web/src/pay.ts"));
    expect(mark).toMatchObject({
      text: "2 agents",
      title: "Being changed by Claude Code (added by Leila) and Codex · api (added by Theo)",
      parts: [{ text: "2 agents", color: "var(--warning)" }],
    });
  });

  it("rolls a closed folder up, and leaves an open one to its files", () => {
    expect(presenceDecoration(presence, folder("server/"))?.text).toBe("Claude · 1 file");
    expect(presenceDecoration(presence, folder("web/src/"))).toMatchObject({
      text: "2 agents · 2 files",
      parts: [{ color: "var(--warning)" }],
    });
    expect(presenceDecoration(presence, folder("web/src/", true))).toBeNull();
    expect(presenceDecoration(presence, folder("we/"))).toBeNull();
  });

  it("follows the tree into a folder of the repository", () => {
    const inside = roomPresence(changes, "/work/shop/", "/work/shop/web");
    expect([...inside.files.keys()]).toEqual(["src/pay.ts", "src/cart.ts"]);
  });

  it("marks nothing it can't place", () => {
    for (const [room, tree] of [
      [null, "/work/shop"],
      ["/work/shop", null],
      ["/work/shop", "/elsewhere"],
      ["/work/shop", "/work/shop-2"],
    ] as const)
      expect(roomPresence(changes, room, tree).files.size).toBe(0);
  });
});

it("shortens an agent's name for a narrow row", () => {
  expect(
    ["Claude Code", "Claude Code 2", "Claude Code · web", "Codex"].map(shortAgentName),
  ).toEqual(["Claude", "Claude 2", "web", "Codex"]);
});
