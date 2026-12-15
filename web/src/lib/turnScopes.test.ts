import { describe, expect, it } from "vitest";
import type { AnyBlock } from "./blocks";
import { turnScopes } from "./turnScopes";

const turn = (itemId: string, agentName: string | null) =>
  ({
    type: "room_agent_changes",
    ctx: { itemId },
    changes: { agentName, files: [] },
  }) as unknown as AnyBlock;

describe("turnScopes", () => {
  it("offers nothing where no turn recorded its changes", () => {
    expect(turnScopes([])).toEqual([]);
  });

  it("offers the newest turn, then each other agent's", () => {
    const blocks = [turn("a", "Codex"), turn("b", "Cursor"), turn("c", "Codex")];
    expect(turnScopes(blocks)).toEqual([
      { turn: "c", label: "Last turn · Codex" },
      { turn: "b", label: "Cursor's last turn" },
    ]);
  });

  it("keeps an earlier turn on screen, loaded or not", () => {
    const blocks = [turn("a", "Codex"), turn("c", "Codex")];
    expect(turnScopes(blocks, "a")[0]).toEqual({ turn: "a", label: "This turn · Codex" });
    expect(turnScopes(blocks, "gone")[0]).toEqual({ turn: "gone", label: "This turn" });
    expect(turnScopes(blocks, "c")).toHaveLength(1);
  });
});
