import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "./identity";
import {
  applyRoomAgentStatus,
  briefSize,
  fetchHandoffBrief,
  fetchSwitchBrief,
  HANDOFF_BRIEF_CAP,
  parseRoomAgent,
  postHandoff,
  postSwitch,
  switchChoices,
  parseRoomMembers,
  roomMembersKey,
  roomMemberSummary,
  composerMentionTargets,
  roomMentionTargets,
  roomTagsOf,
  roomTypingText,
  type RoomMembers,
} from "./roomMembers";

const agent = (key: string, name: string, harness: string, status = "idle") => ({
  key,
  name,
  harness,
  agent_name: `${harness}-ui`,
  status,
  default: key === "claude-code",
  added_by: "u1",
  added_by_name: "Leila Arden",
  session_id: null,
  removable: key !== "claude-code",
});

const parse = (body: unknown) => parseRoomMembers(body) as RoomMembers;

describe("parseRoomMembers", () => {
  it("reads the members and skips malformed rows", () => {
    const members = parse({
      people: [{ id: "u1", name: "Leila Arden", role: "owner" }, { id: "u2" }, null],
      agents: [agent("codex", "Codex", "codex-native", "busy"), { key: "x" }],
      zof: true,
      addable: [{ harness: "claude-native", name: "Claude Code" }, { name: "?" }],
    });
    expect(members).toEqual({
      people: [{ id: "u1", name: "Leila Arden", role: "owner" }],
      agents: [
        {
          key: "codex",
          name: "Codex",
          harness: "codex-native",
          // An unknown status is not taken as working.
          status: "offline",
          isDefault: false,
          addedByName: "Leila Arden",
          removable: true,
          // Only the adder sees the session, so only they may hand its work off.
          canHandOff: false,
          handedOff: false,
        },
      ],
      zof: true,
      addable: [{ harness: "claude-native", name: "Claude Code" }],
      // Sharing stays off, and settings locked, unless the server says otherwise.
      settings: { push: false, base: null },
      canManage: false,
      canSwitch: false,
    });
    expect(parseRoomMembers({ agents: [] })).toBeNull();
  });

  it("reads the room's settings and whether the viewer may change them", () => {
    const members = parse({
      people: [],
      agents: [],
      zof: false,
      settings: { push: true, base: "main" },
      can_manage: true,
    });
    expect(members.settings).toEqual({ push: true, base: "main" });
    expect(members.canManage).toBe(true);
    expect(parse({ people: [], agents: [], settings: { push: "yes", base: 3 } }).settings).toEqual({
      push: false,
      base: null,
    });
  });
});

describe("roomMemberSummary", () => {
  it("counts Zof as an agent when it answers in the room", () => {
    const people = [{ id: "u1", name: "Leila Arden" }];
    const agents = [agent("claude-code", "Claude Code", "claude-native")];
    expect(roomMemberSummary(parse({ people, agents, zof: true }))).toBe("1 person · 2 agents");
    expect(roomMemberSummary(parse({ people, agents, zof: false }))).toBe("1 person · 1 agent");
  });
});

describe("roomMentionTargets", () => {
  const leila = { id: "u1", name: "Leila Arden" };
  const claude = agent("claude-code", "Claude Code", "claude-native");

  it("is empty with one agent, one person and no Zof", () => {
    expect(roomMentionTargets(parse({ people: [leila], agents: [claude], zof: false }))).toEqual(
      [],
    );
    expect(roomMentionTargets(null)).toEqual([]);
  });

  it("lists Zof, then agents, then people", () => {
    const targets = roomMentionTargets(
      parse({
        people: [leila, { id: "u2", name: "Theo Vale" }],
        agents: [claude, agent("codex", "Codex", "codex-native")],
        zof: true,
      }),
    );
    expect(targets.map(({ name, kind }) => `${kind}:${name}`)).toEqual([
      "zof:Zof",
      "agent:Claude Code",
      "agent:Codex",
      "person:Leila Arden",
      "person:Theo Vale",
    ]);
  });
});

describe("composerMentionTargets", () => {
  const leila = { id: "u1", name: "Leila Arden" };
  const claude = agent("claude-code", "Claude Code", "claude-native");
  const rows = (targets: readonly { kind: string; name: string }[]) =>
    targets.map(({ name, kind }) => `${kind}:${name}`);

  it("offers Zof and the session's agent in a session that isn't a room", () => {
    const targets = composerMentionTargets(null, "codex-native");
    expect(rows(targets)).toEqual(["zof:Zof", "agent:Codex"]);
    expect(targets[0]).toMatchObject({ hint: "Check this change" });
    expect(targets[0]!.routesAt?.("hi @", 3, 4)).toBe(true);
    expect(targets[0]!.routesAt?.("@codex ask @", 11, 12)).toBe(false);
  });

  it("offers Zof even in a room with one agent and one person", () => {
    const members = parse({ people: [leila], agents: [claude], zof: true });
    expect(rows(composerMentionTargets(members, "claude-native"))).toEqual([
      "zof:Zof",
      "agent:Claude Code",
    ]);
  });

  it("lists the room's agents and #66's people", () => {
    const members = parse({
      people: [leila, { id: "u2", name: "Theo Vale" }],
      agents: [claude, agent("codex", "Codex", "codex-native")],
      zof: true,
    });
    expect(rows(composerMentionTargets(members, "claude-native"))).toEqual([
      "zof:Zof",
      "agent:Claude Code",
      "agent:Codex",
      "person:Leila Arden",
      "person:Theo Vale",
    ]);
  });

  it("offers Zof first as not connected where the server has no Zof, opening the invite", () => {
    const members = parse({ people: [leila], agents: [claude], zof: false });
    const targets = composerMentionTargets(members, "claude-native", "server");
    expect(rows(targets)).toEqual(["zof:Zof", "agent:Claude Code"]);
    expect(targets[0]).toMatchObject({ hint: "Not connected", invite: "server" });
    // Offered anywhere: picking it inserts nothing, so it never misroutes.
    expect(targets[0]!.routesAt).toBeUndefined();
  });

  it("offers Zof as not connected in a solo session when the server says so", () => {
    const targets = composerMentionTargets(null, "codex-native", "connection");
    expect(rows(targets)).toEqual(["zof:Zof", "agent:Codex"]);
    expect(targets[0]).toMatchObject({ hint: "Not connected", invite: "connection" });
  });

  it("treats a room that says zof: false as not connected even when server info is silent", () => {
    const members = parse({ people: [leila], agents: [claude], zof: false });
    const targets = composerMentionTargets(members, "claude-native", null);
    expect(rows(targets)).toEqual(["zof:Zof", "agent:Claude Code"]);
    expect(targets[0]).toMatchObject({ hint: "Not connected", invite: "server" });
    expect(targets[0]!.routesAt).toBeUndefined();
  });

  it("fails open only when neither the room nor the server has answered", () => {
    const targets = composerMentionTargets(null, "claude-native", null);
    expect(targets[0]).toMatchObject({ name: "Zof", hint: "Check this change" });
    expect(targets[0]!.invite).toBeUndefined();
  });

  it("never offers Zof in a Zof session or without a native coding agent", () => {
    expect(rows(composerMentionTargets(null, "zof"))).toEqual([]);
    expect(rows(composerMentionTargets(null, "zof", "server"))).toEqual([]);
    expect(rows(composerMentionTargets(null, "claude-sdk", "server"))).toEqual([]);
    // Zof's direct path needs a native coding agent.
    expect(rows(composerMentionTargets(null, "claude-sdk"))).toEqual([]);
  });
});

describe("roomTagsOf", () => {
  it("routes by the session's agents, the default one flagged", () => {
    const codex = agent("codex", "Codex", "codex-native");
    expect(roomTagsOf(parse({ people: [], agents: [codex], zof: true }), "codex-native")).toEqual({
      zof: true,
      native: true,
      agents: [{ key: "codex", name: "Codex", harness: "codex-native", isDefault: false }],
    });
    expect(roomTagsOf(null, "claude-sdk")).toEqual({ zof: true, native: false, agents: [] });
    expect(roomTagsOf(parse({ people: [], agents: [], zof: false }), "codex-native").zof).toBe(
      false,
    );
  });
});

describe("room agent status", () => {
  const members = () =>
    parse({
      people: [],
      agents: [
        agent("claude-code", "Claude Code", "claude-native", "working"),
        agent("codex", "Codex", "codex-native"),
      ],
      zof: true,
    });

  it("names the working agents", () => {
    expect(roomTypingText(null)).toBeNull();
    expect(roomTypingText(members())).toBe("Claude Code is typing…");
    const client = new QueryClient();
    client.setQueryData(roomMembersKey("room"), members());
    applyRoomAgentStatus(client, "room", "codex", "working");
    expect(roomTypingText(client.getQueryData(roomMembersKey("room")) ?? null)).toBe(
      "Claude Code and Codex are typing…",
    );
    applyRoomAgentStatus(client, "room", "claude-code", "idle");
    applyRoomAgentStatus(client, "room", "codex", "idle");
    expect(roomTypingText(client.getQueryData(roomMembersKey("room")) ?? null)).toBeNull();
    client.clear();
  });

  it("re-reads the members for an agent it does not know yet", async () => {
    const client = new QueryClient();
    client.setQueryData(roomMembersKey("room"), members());
    applyRoomAgentStatus(client, "room", "cursor", "working");
    expect(client.getQueryState(roomMembersKey("room"))?.isInvalidated).toBe(true);
    client.clear();
  });
});

describe("hand-off", () => {
  afterEach(() => vi.restoreAllMocks());

  it("lets only the adder hand off a started, non-default agent that hasn't handed off", () => {
    const row = (extra: Record<string, unknown>) =>
      parseRoomAgent({ ...agent("codex", "Codex", "codex-native"), ...extra });
    expect(row({ session_id: "s1" })).toMatchObject({ canHandOff: true, handedOff: false });
    expect(row({ session_id: null })?.canHandOff).toBe(false);
    expect(row({ session_id: "s1", idle: true })).toMatchObject({
      canHandOff: false,
      handedOff: true,
    });
    expect(
      parseRoomAgent({ ...agent("claude-code", "Claude Code", "claude-native"), session_id: "s" })
        ?.canHandOff,
    ).toBe(false);
  });

  it("sizes a brief in characters and about a quarter as many tokens", () => {
    expect(briefSize("x".repeat(4210))).toEqual({
      chars: 4210,
      tokens: 1053,
      line: "4,210 characters · about 1,053 tokens",
      over: false,
    });
    // Counted like the server: one character per code point.
    expect(briefSize("😀").chars).toBe(1);
    expect(briefSize("x".repeat(HANDOFF_BRIEF_CAP + 1)).over).toBe(true);
    expect(briefSize("x".repeat(HANDOFF_BRIEF_CAP)).over).toBe(false);
  });

  it("reads the draft and posts the Start to the agent's hand-off route", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_path, init) =>
        init?.method === "POST"
          ? Response.json(
              { key: "codex-2", name: "Codex 2", harness: "codex-native" },
              { status: 201 },
            )
          : Response.json({ brief: "Goal", chars: 4, tokens: 1 }),
      );
    expect(await fetchHandoffBrief("room 1", "co/dex", true)).toEqual({
      brief: "Goal",
      chars: 4,
      tokens: 1,
    });
    expect(fetch).toHaveBeenCalledWith(
      "/v1/sessions/room%201/agents/co%2Fdex/handoff?with_diff=true",
      {
        signal: undefined,
      },
    );
    await postHandoff("room 1", "co/dex", {
      harness: "codex-native",
      brief: "Goal",
      withDiff: false,
    });
    expect(fetch).toHaveBeenLastCalledWith("/v1/sessions/room%201/agents/co%2Fdex/handoff", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ harness: "codex-native", brief: "Goal", with_diff: false }),
    });
  });

  it("refuses a draft the server didn't send in full", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(Response.json({ chars: 3 }));
    await expect(fetchHandoffBrief("r", "k", false)).rejects.toThrow(
      "The server didn't send the brief. Try again.",
    );
  });

  it("carries the server's reason when the Start is refused", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      Response.json(
        { error: { code: "conflict", message: "Codex is working. Hand off when its turn ends." } },
        { status: 409 },
      ),
    );
    await expect(
      postHandoff("r", "k", { harness: "claude-native", brief: "b", withDiff: false }),
    ).rejects.toThrow("Codex is working. Hand off when its turn ends.");
  });
});

describe("switching the room's agent", () => {
  afterEach(() => vi.restoreAllMocks());

  const members = (extra: Record<string, unknown>) =>
    parse({
      people: [],
      agents: [agent("claude-code", "Claude Code", "claude-native")],
      addable: [
        { harness: "claude-native", name: "Claude Code" },
        { harness: "codex-native", name: "Codex" },
        { harness: "cursor-native", name: "Cursor", blocked: "Not installed on studio" },
      ],
      ...extra,
    });

  it("offers the ready kinds other than the default agent's, only when the server allows it", () => {
    expect(switchChoices(members({ can_switch: true }))).toEqual([
      { harness: "codex-native", name: "Codex" },
    ]);
    // Missing or anything but true hides the switch: fail closed.
    expect(switchChoices(members({}))).toEqual([]);
    expect(switchChoices(members({ can_switch: "yes" }))).toEqual([]);
    expect(switchChoices(members({ can_switch: false }))).toEqual([]);
  });

  it("reads the draft and posts the Start to the room's switch route", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (_path, init) =>
        init?.method === "POST"
          ? Response.json(
              { key: "codex", name: "Codex", harness: "codex-native", default: true },
              { status: 201 },
            )
          : Response.json({ brief: "Goal", chars: 4, tokens: 1 }),
      );
    expect(await fetchSwitchBrief("room 1", true)).toEqual({ brief: "Goal", chars: 4, tokens: 1 });
    expect(fetch).toHaveBeenCalledWith("/v1/sessions/room%201/main/switch?with_diff=true", {
      signal: undefined,
    });
    const started = await postSwitch("room 1", {
      harness: "codex-native",
      brief: "Goal",
      withDiff: false,
      stopBackground: true,
    });
    expect(started).toMatchObject({ key: "codex", isDefault: true });
    expect(fetch).toHaveBeenLastCalledWith("/v1/sessions/room%201/main/switch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        harness: "codex-native",
        brief: "Goal",
        with_diff: false,
        stop_background: true,
      }),
    });
  });

  it("carries the server's reason when the switch is refused", async () => {
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
      Response.json(
        { error: { code: "forbidden", message: "Only the room's owner can switch its agent." } },
        { status: 403 },
      ),
    );
    await expect(
      postSwitch("r", { harness: "codex-native", brief: "b", withDiff: false }),
    ).rejects.toThrow("Only the room's owner can switch its agent.");
  });
});
