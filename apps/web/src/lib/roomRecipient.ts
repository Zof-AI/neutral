import { useMemo, useSyncExternalStore } from "react";
import { getCurrentUserId } from "./identity";
import type { ReplyDraft } from "./replyDraft";
import type { RoomAgent, useRoomMembersState } from "./roomMembers";
import { openingRoomTag, routedTagSpans, type RoomTags } from "./roomTags";

const STORAGE_KEY = "zof-neutral:room-recipients";
// Oldest choices drop out, so rooms nobody opens again don't pile up in storage.
const MAX_ROOMS = 100;

/** The picked agent's key, and its name so the page can still name it once it is gone. */
type Choice = [key: string, name: string];

const listeners = new Set<() => void>();
// This tab's choices while storage refuses to save them, so picking still works.
const unsaved = new Map<string, Choice | null>();

// Two people can share a browser, so each has their own choice.
const choiceKey = (room: string) => `${getCurrentUserId() ?? ""}|${room}`;

const isChoice = (value: unknown): value is Choice =>
  Array.isArray(value) && value.length === 2 && value.every((part) => typeof part === "string");

function saved(): Record<string, Choice> {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "{}");
    if (value === null || typeof value !== "object") return {};
    return Object.fromEntries(
      Object.entries(value).filter((entry): entry is [string, Choice] => isChoice(entry[1])),
    );
  } catch {
    return {};
  }
}

function store(room: string, choice: Choice | null): void {
  const key = choiceKey(room);
  const { [key]: _previous, ...others } = saved();
  const entries = Object.entries(others);
  if (choice) entries.push([key, choice]);
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(Object.fromEntries(entries.slice(-MAX_ROOMS))),
    );
    unsaved.delete(key);
  } catch {
    unsaved.set(key, choice);
  }
  listeners.forEach((listener) => listener());
}

/** Send this room's untagged messages to *agent* until the person picks another. */
export function pickRoomRecipient(room: string, agent: Pick<RoomAgent, "key" | "name">): void {
  store(room, [agent.key, agent.name]);
}

/** Drop a choice that no longer works, once the person has sent past the notice about it. */
export function forgetRoomRecipient(room: string): void {
  store(room, null);
}

function subscribe(listener: () => void): () => void {
  const onStorage = (event: StorageEvent) => {
    if (event.key === null || event.key === STORAGE_KEY) listener();
  };
  listeners.add(listener);
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}

/** Who untagged messages reach: the room's own agent, or the agent it was switched to. */
function roomMainAgent(agents: readonly RoomAgent[]): RoomAgent | null {
  let main = agents.find((agent) => agent.isDefault) ?? null;
  const seen = new Set<string>();
  while (main?.handedOff && main.handedTo && !seen.has(main.key)) {
    seen.add(main.key);
    const next: string = main.handedTo;
    main = agents.find((agent) => agent.key === next) ?? main;
  }
  return main;
}

export interface RoomRecipient {
  /** Who the next untagged message goes to; null where there is nobody to choose between. */
  recipient: RoomAgent | null;
  /** Why it isn't the agent the person picked, in a sentence; null while it is. */
  lost: string | null;
  /** The person picked someone, but who is in the room isn't known yet: don't send for now. */
  pending: boolean;
}

/**
 * The person's choice for this room while that agent takes messages, else the room's own agent.
 * An offline agent keeps the choice: a message starts it, and the room says when it can't.
 */
export function useRoomRecipient(
  room: string | null | undefined,
  { members, state }: ReturnType<typeof useRoomMembersState>,
): RoomRecipient {
  // A string, so an unchanged choice is the same snapshot on every read.
  const snapshot = useSyncExternalStore(subscribe, () => {
    if (!room) return "";
    const key = choiceKey(room);
    const choice = unsaved.has(key) ? unsaved.get(key) : saved()[key];
    return choice ? JSON.stringify(choice) : "";
  });
  return useMemo(() => {
    if (!members) {
      const lost =
        snapshot && state === "failed"
          ? "Couldn't load who is in this room. Your messages go to the room's own agent."
          : null;
      return { recipient: null, lost, pending: snapshot !== "" && state === "loading" };
    }
    const main = roomMainAgent(members.agents);
    const choice = snapshot ? (JSON.parse(snapshot) as Choice) : null;
    const picked =
      choice &&
      members.agents.find(
        // The name too: a later agent can get a removed one's key.
        (agent) => agent.key === choice[0] && agent.name === choice[1],
      );
    const several = members.agents.length > 1;
    if (!choice || (picked && !picked.handedOff)) {
      return { recipient: several ? (picked ?? main) : null, lost: null, pending: false };
    }
    const why = picked ? "handed off its work" : "is no longer in this room";
    const now = main ? main.name : "the room's own agent";
    return {
      recipient: several ? main : null,
      lost: `${choice[1]} ${why}. Your messages go to ${now} now.`,
      pending: false,
    };
  }, [members, state, snapshot]);
}

// A list, quote, heading, table or code fence only starts on a line of its own.
const BLOCK_START = /^\s*(?:```|~~~|[-*+>#|]|\d+[.)]\s)/;

/**
 * The message with the chosen agent's tag in front, so it takes the same path as a typed "@".
 * What the person typed wins: a tag or an @Zof is kept, and *command* (one this session knows)
 * stays with the room's own agent. *asTyped* puts the tag in front whatever the text says.
 */
export function addressMessage(
  draft: ReplyDraft,
  plainText: string,
  recipient: RoomAgent | null,
  tags: RoomTags,
  { command = false, asTyped = false }: { command?: boolean; asTyped?: boolean } = {},
): { draft: ReplyDraft; plainText: string } {
  const unchanged = { draft, plainText };
  if (!recipient || command) return unchanged;
  if (asTyped) return inFront(recipient, draft, plainText);
  if (draft.quotes.length === 0) {
    const typed = openingRoomTag(plainText, tags.agents) || routedTagSpans(plainText, tags).length;
    return typed || recipient.isDefault ? unchanged : inFront(recipient, draft, plainText);
  }
  // A reply is sent with its quote first, so a tag typed below the quote moves above it.
  const typed = [...draft.quotes.map((quote) => quote.before), draft.text];
  const opening = typed.findIndex((text) => text.trim() !== "");
  const tag = opening < 0 ? null : openingRoomTag(typed[opening]!, tags.agents);
  if (tag && opening > 0 && tag.kind !== "zof") {
    typed[0] = tag.tag;
    typed[opening] = tag.rest.replace(/^[\s,:;]+/, "");
    const quotes = draft.quotes.map((quote, index) => ({ ...quote, before: typed[index]! }));
    return { draft: { ...draft, quotes, text: typed.at(-1)! }, plainText };
  }
  if (tag || recipient.isDefault || routedTagSpans(typed.join("\n\n"), tags).length > 0) {
    return unchanged;
  }
  return inFront(recipient, draft, plainText);
}

function inFront(
  { name }: RoomAgent,
  draft: ReplyDraft,
  plainText: string,
): { draft: ReplyDraft; plainText: string } {
  const [first, ...rest] = draft.quotes;
  if (!first) return { draft, plainText: tagged(name, plainText) };
  const before = tagged(name, first.before);
  return { draft: { ...draft, quotes: [{ ...first, before }, ...rest] }, plainText };
}

/** The first words the person typed, which in a quoted reply can sit below the quote. */
export function openingText(draft: ReplyDraft, plainText: string): string {
  if (draft.quotes.length === 0) return plainText;
  const typed = [...draft.quotes.map((quote) => quote.before), draft.text];
  return typed.find((text) => text.trim() !== "") ?? "";
}

/** The same message with those first words replaced. */
export function withOpeningText(
  draft: ReplyDraft,
  plainText: string,
  opening: string,
): { draft: ReplyDraft; plainText: string } {
  if (draft.quotes.length === 0) return { draft, plainText: opening };
  const index = draft.quotes.findIndex((quote) => quote.before.trim() !== "");
  if (index < 0) return { draft: { ...draft, text: opening }, plainText };
  const quotes = draft.quotes.map((quote, at) =>
    at === index ? { ...quote, before: opening } : quote,
  );
  return { draft: { ...draft, quotes }, plainText };
}

/** The comma ends the name: "@Claude Code 2 tests fail" would reach an agent "Claude Code 2". */
function tagged(name: string, text: string): string {
  if (text.trim() === "") return `@${name}`;
  return BLOCK_START.test(text) ? `@${name}\n${text}` : `@${name}, ${text.trimStart()}`;
}
