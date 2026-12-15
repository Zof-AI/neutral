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
import type { RoomTags } from "./roomTags";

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
  const address = (text: string, to = finisher) => addressMessage(plain(text), text, to, tags);

  it("tags the chosen agent as the @ menu would", () => {
    expect(address("add a test").plainText).toBe("@Claude Code · Menu finisher add a test");
  });

  it("leaves a message to the room's own agent as typed", () => {
    expect(address("add a test", main).plainText).toBe("add a test");
  });

  it.each([
    "@Codex, review this",
    "@Menu finisher, go",
    "@Zof, check this",
    // Zof hears this one anywhere, and a tag for an agent that isn't here is answered as such.
    "why does this fail @Zof?",
    "@Goose, go",
    "/compact",
  ])("lets what was typed win: %s", (text) => {
    expect(address(text).plainText).toBe(text);
  });

  it("still tags a message that only mentions someone further on", () => {
    expect(address("ask like @Codex did").plainText).toBe(
      "@Claude Code · Menu finisher ask like @Codex did",
    );
  });

  it("tags a message that is only attachments", () => {
    expect(address("").plainText).toBe("@Claude Code · Menu finisher");
  });

  it("puts the tag before a quoted reply, not inside the quote", () => {
    const draft = { quotes: [{ id: "q", before: "", text: "Soup 4" }], text: "make it 5" };
    const sent = addressMessage(draft, "make it 5", finisher, tags);
    expect(sent.draft.quotes[0]).toEqual({
      id: "q",
      before: "@Claude Code · Menu finisher",
      text: "Soup 4",
    });
    expect(sent.draft.text).toBe("make it 5");
    expect(draft.quotes[0].before).toBe("");
  });
});

describe("useRoomRecipient", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("u1");
  });
  afterEach(() => vi.restoreAllMocks());

  const read = (id: string, members: RoomMembers | null) =>
    renderHook(() => useRoomRecipient(id, members)).result.current;
  const recipient = (id: string, members: RoomMembers | null) => read(id, members).recipient?.key;

  it("is nobody until the room has agents to choose between", () => {
    expect(recipient("r1", null)).toBeUndefined();
    expect(recipient("r1", room(main))).toBeUndefined();
    expect(read("r1", room(main, finisher))).toEqual({ recipient: main, lost: null });
  });

  it("keeps the choice for that room and person only", () => {
    const members = room(main, finisher);
    const { result } = renderHook(() => useRoomRecipient("r1", members));
    act(() => pickRoomRecipient("r1", finisher));
    expect(result.current).toEqual({ recipient: finisher, lost: null });
    // A new page reads the same choice.
    expect(recipient("r1", members)).toBe("menu-finisher");
    expect(recipient("r2", members)).toBe("codex");
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("u2");
    expect(recipient("r1", members)).toBe("codex");
  });

  it("keeps an offline agent: a message starts it", () => {
    pickRoomRecipient("r1", finisher);
    const offline = { ...finisher, status: "offline" as const };
    expect(read("r1", room(main, offline))).toEqual({ recipient: offline, lost: null });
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
    expect(read("r1", null).lost).toBeNull();
    forgetRoomRecipient("r1");
    expect(read("r1", room(main, ...others)).lost).toBeNull();
  });

  it("survives unreadable storage", () => {
    localStorage.setItem("zof-neutral:room-recipients", "{not json");
    expect(recipient("r1", room(main, finisher))).toBe("codex");
    act(() => pickRoomRecipient("r1", finisher));
    expect(recipient("r1", room(main, finisher))).toBe("menu-finisher");
  });
});
