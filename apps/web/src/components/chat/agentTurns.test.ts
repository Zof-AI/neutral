import { describe, expect, it } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { agentRunMarks, sessionTurnAgent, turnAgentResolver } from "./agentTurns";

function reply(responseId: string, agent?: string): Bubble {
  return {
    kind: "assistant",
    responseId,
    stableId: responseId,
    lifecycle: "completed",
    error: null,
    items: [],
    ...(agent !== undefined ? { agent } : {}),
  };
}

function ask(itemId: string): Bubble {
  return { kind: "user", itemId, content: [] };
}

const opencode = { agentName: "opencode-native-ui", harness: "opencode-native", model: null };

describe("sessionTurnAgent", () => {
  it("names a stock native agent by its product", () => {
    expect(sessionTurnAgent(opencode)?.name).toBe("OpenCode");
  });

  it("names a custom agent with its harness", () => {
    const agent = sessionTurnAgent({
      agentName: "file-reviewer",
      harness: "codex-native",
      model: null,
    });
    expect(agent?.name).toBe("File-reviewer · Codex");
    expect(agent?.icon).toEqual({ name: "file-reviewer", harness: "codex-native" });
  });

  it("names a brain-harness agent with the harness label", () => {
    const agent = sessionTurnAgent(
      { agentName: "polly", harness: "pi", model: null },
      { pi: "Pi" },
    );
    expect(agent?.name).toBe("Polly · Pi");
  });

  it("carries the session's model for the tooltip", () => {
    expect(sessionTurnAgent({ ...opencode, model: "opencode/big-pickle" })?.model).toBe(
      "opencode/big-pickle",
    );
  });

  it("knows nothing when the session names no agent or harness", () => {
    expect(sessionTurnAgent({ agentName: null, harness: null, model: null })).toBeNull();
  });
});

describe("agentRunMarks", () => {
  const resolve = turnAgentResolver(sessionTurnAgent(opencode));

  it("heads each run of one agent's turns once and marks a switch", () => {
    const bubbles = [
      reply("r1", "opencode-native-ui"),
      ask("u1"),
      reply("r2", "opencode"),
      ask("u2"),
      reply("r3", "codex-native-ui"),
      reply("r4", "codex-native-ui"),
      ask("u3"),
      reply("r5", "opencode-native-ui"),
    ];
    const marks = agentRunMarks(bubbles, resolve);
    expect([...marks.keys()]).toEqual([0, 4, 7]);
    expect(marks.get(0)).toMatchObject({ switched: false, agent: { name: "OpenCode" } });
    expect(marks.get(4)).toMatchObject({ switched: true, agent: { name: "Codex" } });
    expect(marks.get(7)).toMatchObject({ switched: true, agent: { name: "OpenCode" } });
  });

  it("falls back to the session's agent when a turn records none", () => {
    const marks = agentRunMarks([reply("r1"), ask("u1"), reply("r2")], resolve);
    expect([...marks.keys()]).toEqual([0]);
    expect(marks.get(0)?.agent.name).toBe("OpenCode");
  });

  it("never guesses an unrecognised agent, keeping the session's", () => {
    const marks = agentRunMarks([reply("r1"), reply("r2", "someone-else")], resolve);
    expect([...marks.keys()]).toEqual([0]);
  });

  it("keeps the session's custom name for turns its own harness wrote", () => {
    const custom = turnAgentResolver(
      sessionTurnAgent({ agentName: "file-reviewer", harness: "codex-native", model: "gpt-5" }),
    );
    const marks = agentRunMarks([reply("r1", "codex-native-ui")], custom);
    expect(marks.get(0)?.agent).toMatchObject({ name: "File-reviewer · Codex", model: "gpt-5" });
  });

  it("names a reply by its recorded speaker while it streams", () => {
    const marks = agentRunMarks([reply("r1"), reply("r2", "Codex")], resolve);
    expect(marks.get(1)).toMatchObject({ switched: true, agent: { name: "Codex" } });
  });

  it("lets Zof's own replies keep their header without breaking the run", () => {
    const zof = "zof_speaker_" + "a".repeat(32);
    const marks = agentRunMarks(
      [reply("r1", "opencode-native-ui"), reply(zof, "zof"), reply("r2", "opencode-native-ui")],
      resolve,
    );
    expect([...marks.keys()]).toEqual([0]);
  });

  it("names room members without calling it a switch", () => {
    const room = (n: string) => "room_agent_" + n.repeat(32);
    const marks = agentRunMarks(
      [reply(room("a"), "claude-native-ui"), reply(room("b"), "codex-native-ui")],
      turnAgentResolver(null),
    );
    expect(marks.get(0)).toMatchObject({ switched: false, agent: { name: "Claude Code" } });
    expect(marks.get(1)).toMatchObject({ switched: false, agent: { name: "Codex" } });
  });

  it("never calls the room's own agent streaming its turn a switch after a hand-off", () => {
    const claude = turnAgentResolver(
      sessionTurnAgent({ agentName: "claude-native-ui", harness: "claude-native", model: null }),
    );
    const room = (n: string, agent: string, key: string, name: string) => ({
      ...reply("room_agent_" + n.repeat(32), agent),
      roomAgent: { key, name, failed: false },
    });
    const marks = agentRunMarks(
      [
        reply("resp_claude_" + "a".repeat(32), "claude-native-ui"),
        room("b", "codex-native-ui", "codex", "Codex"),
        // The own agent's live turn streams under its native id, not a room id.
        reply("resp_claude_" + "c".repeat(32), "claude-native-ui"),
        // A card the next agent streams before its first reply lands.
        reply("resp_" + "e".repeat(24)),
        room("d", "codex-native-ui", "codex-2", "Codex 2"),
      ],
      claude,
    );
    expect([...marks.values()].some((mark) => mark.switched)).toBe(false);
    expect(marks.get(4)?.agent.name).toBe("Codex 2");
  });

  it("tells two room agents of one kind apart", () => {
    const room = (n: string, key: string, name: string) => ({
      ...reply("room_agent_" + n.repeat(32), "codex-native-ui"),
      roomAgent: { key, name, failed: false },
    });
    const marks = agentRunMarks(
      [
        room("a", "codex", "Codex"),
        room("b", "codex-2", "Codex 2"),
        room("c", "codex-2", "Codex 2"),
      ],
      resolve,
    );
    expect([...marks.values()].map((mark) => mark.agent.name)).toEqual(["Codex", "Codex 2"]);
    expect(marks.get(1)?.agent.icon.harness).toBe("codex-native");
  });

  it("shows nothing when nothing names the agent", () => {
    expect(agentRunMarks([reply("r1")], turnAgentResolver(null)).size).toBe(0);
  });
});
