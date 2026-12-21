import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as identity from "./identity";
import type { RoomAgent, RoomMembers } from "./roomMembers";
import {
  addressMessage,
  forgetRoomRecipient,
  pickRoomRecipient,
  useRoomRecipient,
} from "./roomRecipient";
import { serializeReplyDraft } from "./replyDraft";
import { taggedAgentTurns, type RoomTags } from "./roomTags";

const agent = (key: string, name: string, extra: Partial<RoomAgent> = {}): RoomAgent => ({
  key,
  name,
  harness: "claude-native",
  status: "idle",
  isDefault: false,
  addedByName: "Leila Arden",
  removable: true,
  canHandOff: false,
  handedOff: false,
  ...extra,
});
const main = agent("codex", "Codex", { harness: "codex-native", isDefault: true });
const finisher = agent("menu-finisher", "Claude Code · Menu finisher");
const room = (...agents: RoomAgent[]): RoomMembers => ({
  people: [{ id: "u1", name: "Leila Arden", role: "owner" }],
  agents,
  zof: true,
  addable: [],
});
const tags: RoomTags = { zof: true, native: true, agents: [main, finisher] };
const plain = (text: string) => ({ quotes: [], text });

describe("addressMessage", () => {
  const address = (text: string, to = finisher, command = false) =>
    addressMessage(plain(text), text, to, tags, { command });

  it("tags the picked agent, ending its name so the next word can't extend it", () => {
    expect(address("add a test").plainText).toBe("@Claude Code · Menu finisher, add a test");
    const claude = agent("claude", "Claude Code");
    const second = agent("claude-2", "Claude Code 2");
    const both = [main, claude, second];
    const sent = addressMessage(plain("2 tests fail"), "2 tests fail", claude, {
      ...tags,
      agents: both,
    }).plainText;
    expect(taggedAgentTurns(sent, both).map((turn) => turn.key)).toEqual(["claude"]);
  });

  it.each(["- one\n- two", "```\ncode\n```", "> quoted", "1. first", "# Title"])(
    "keeps a block on its own line: %j",
    (text) => {
      const sent = address(text).plainText;
      expect(sent).toBe(`@Claude Code · Menu finisher\n${text}`);
      expect(taggedAgentTurns(sent, tags.agents).map((turn) => turn.key)).toEqual([
        "menu-finisher",
      ]);
    },
  );

  it("leaves a message to the room's own agent as typed", () => {
    expect(address("add a test", main).plainText).toBe("add a test");
  });

  it("leaves a message to the agent the room's own agent was switched to as typed", () => {
    // Untagged, the room sends it to whoever holds the work when it arrives, even mid-hand-off.
    const successor = { ...finisher, takesUntagged: true };
    expect(address("add a test", successor).plainText).toBe("add a test");
  });

  it.each([
    "@Codex, review this",
    "@Menu finisher, go",
    "@Zof, check this",
    // Zof hears this one anywhere, and a tag for an agent that isn't here is answered as such.
    "why does this fail @Zof?",
    "@Goose, go",
  ])("lets what was typed win: %s", (text) => {
    expect(address(text).plainText).toBe(text);
  });

  it("leaves a known command alone, but not words that only look like one", () => {
    expect(address("/compact", finisher, true).plainText).toBe("/compact");
    expect(address("/tmp is full").plainText).toBe("@Claude Code · Menu finisher, /tmp is full");
  });

  it("still tags a message that only mentions someone further on", () => {
    expect(address("ask like @Codex did").plainText).toBe(
      "@Claude Code · Menu finisher, ask like @Codex did",
    );
  });

  it("tags a message that is only attachments", () => {
    expect(address("").plainText).toBe("@Claude Code · Menu finisher");
  });

  describe("in a quoted reply, which is sent with the quote first", () => {
    const reply = (text: string, to = finisher) => {
      const draft = { quotes: [{ id: "q", before: "", text: "Soup 4" }], text };
      const sent = serializeReplyDraft(addressMessage(draft, text, to, tags).draft);
      return { sent, reached: taggedAgentTurns(sent, tags.agents).map((turn) => turn.key) };
    };

    it("puts the picked agent's tag before the quote", () => {
      expect(reply("make it 5")).toEqual({
        sent: "@Claude Code · Menu finisher\n\n> Soup 4\n\nmake it 5",
        reached: ["menu-finisher"],
      });
    });

    it.each([finisher, main])("moves a tag typed below the quote above it, picked: $key", (to) => {
      expect(reply("@Codex, make it 5", to)).toEqual({
        sent: "@Codex\n\n> Soup 4\n\nmake it 5",
        reached: ["codex"],
      });
      // Not in this room: the server answers that, instead of someone else doing the work.
      expect(reply("@Goose, make it 5", to).sent).toBe("@Goose\n\n> Soup 4\n\nmake it 5");
    });
  });
});

describe("useRoomRecipient", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("u1");
  });
  afterEach(() => vi.restoreAllMocks());

  const ready = (members: RoomMembers | null) => ({
    members,
    state: members ? ("ready" as const) : ("loading" as const),
  });
  const read = (id: string, members: RoomMembers | null) =>
    renderHook(() => useRoomRecipient(id, ready(members))).result.current;
  const recipient = (id: string, members: RoomMembers | null) => read(id, members).recipient?.key;

  it("is nobody until the room has agents to choose between", () => {
    expect(recipient("r1", null)).toBeUndefined();
    expect(recipient("r1", room(main))).toBeUndefined();
    expect(read("r1", room(main, finisher))).toEqual({
      recipient: main,
      lost: null,
      pending: false,
    });
  });

  it("keeps the choice for that room and person only", () => {
    const members = room(main, finisher);
    const { result } = renderHook(() => useRoomRecipient("r1", ready(members)));
    act(() => pickRoomRecipient("r1", finisher));
    expect(result.current).toEqual({ recipient: finisher, lost: null, pending: false });
    // A new page reads the same choice.
    expect(recipient("r1", members)).toBe("menu-finisher");
    expect(recipient("r2", members)).toBe("codex");
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("u2");
    expect(recipient("r1", members)).toBe("codex");
  });

  it("keeps an offline agent: a message starts it", () => {
    pickRoomRecipient("r1", finisher);
    const offline = { ...finisher, status: "offline" as const };
    expect(read("r1", room(main, offline))).toEqual({
      recipient: offline,
      lost: null,
      pending: false,
    });
  });

  it.each([
    [
      "left",
      [agent("other", "Goose")],
      "Claude Code · Menu finisher is no longer in this room. Your messages go to Codex now.",
    ],
    [
      "was the only other agent",
      [],
      "Claude Code · Menu finisher is no longer in this room. Your messages go to Codex now.",
    ],
    [
      "handed off",
      [{ ...finisher, handedOff: true }],
      "Claude Code · Menu finisher handed off its work. Your messages go to Codex now.",
    ],
  ])("says so when the picked agent %s", (_why, others, sentence) => {
    pickRoomRecipient("r1", finisher);
    const now = read("r1", room(main, ...others));
    expect(now.lost).toBe(sentence);
    expect(now.recipient?.key).toBe(others.length > 0 ? "codex" : undefined);
    // Still loading isn't the same as gone.
    expect(read("r1", null)).toEqual({ recipient: null, lost: null, pending: true });
    forgetRoomRecipient("r1");
    expect(read("r1", room(main, ...others)).lost).toBeNull();
  });

  it("says so when the room's members can't be read, and stays quiet without a choice", () => {
    const state = (value: "failed" | "none" | "loading") =>
      renderHook(() => useRoomRecipient("r1", { members: null, state: value })).result.current;
    expect(state("loading").pending).toBe(false);
    pickRoomRecipient("r1", finisher);
    expect(state("failed").lost).toBe(
      "Couldn't load who is in this room. Your messages go to the room's own agent.",
    );
    expect(state("failed").pending).toBe(false);
    expect(state("none")).toEqual({ recipient: null, lost: null, pending: false });
  });

  it("sends to the agent the room's own agent was switched to", () => {
    const switched = { ...main, handedOff: true, handedTo: "menu-finisher" };
    expect(read("r1", room(switched, finisher))).toEqual({
      recipient: finisher,
      lost: null,
      pending: false,
    });
    pickRoomRecipient("r1", main);
    expect(read("r1", room(switched, finisher)).lost).toBe(
      "Codex handed off its work. Your messages go to Claude Code · Menu finisher now.",
    );
  });

  it("doesn't hand the choice to a later agent that got the same key", () => {
    pickRoomRecipient("r1", { key: "claude", name: "Claude Code" });
    const later = agent("claude", "Claude Code · Painter");
    expect(read("r1", room(main, later)).lost).toContain("Claude Code is no longer in this room.");
  });

  it("survives unreadable storage", () => {
    localStorage.setItem("zof-neutral:room-recipients", "{not json");
    expect(recipient("r1", room(main, finisher))).toBe("codex");
    act(() => pickRoomRecipient("r1", finisher));
    expect(recipient("r1", room(main, finisher))).toBe("menu-finisher");
  });
});
