import { useMemo, useSyncExternalStore } from "react";
import { isSlashCommandText } from "@/components/SlashCommandMenu";
import { getCurrentUserId } from "./identity";
import type { ReplyDraft } from "./replyDraft";
import type { RoomAgent, RoomMembers } from "./roomMembers";
import { routedTagSpans, startsWithRoomTag, type RoomTags } from "./roomTags";

const STORAGE_KEY = "zof-neutral:room-recipients";
// Oldest choices drop out, so rooms nobody opens again don't pile up in storage.
const MAX_ROOMS = 100;

/** The picked agent's key, and its name so the page can still name it once it is gone. */
type Choice = [key: string, name: string];

const listeners = new Set<() => void>();
// This tab's choices while storage refuses to save them, so picking still works.
let unsaved: Record<string, Choice | null> = {};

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
    unsaved = {};
  } catch {
    unsaved = { ...unsaved, [key]: choice };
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

export interface RoomRecipient {
  /** Who the next untagged message goes to; null where there is nobody to choose between. */
  recipient: RoomAgent | null;
  /** Why it isn't the agent the person picked, in a sentence; null while it is. */
  lost: string | null;
}

/**
 * The person's choice for this room while that agent takes messages, else the room's own agent.
 * An offline agent keeps the choice: a message starts it, and the room says when it can't.
 */
export function useRoomRecipient(
  room: string | null | undefined,
  members: RoomMembers | null,
): RoomRecipient {
  // A string, so an unchanged choice is the same snapshot on every read.
  const snapshot = useSyncExternalStore(subscribe, () => {
    if (!room) return "";
    const key = choiceKey(room);
    const choice = key in unsaved ? unsaved[key] : saved()[key];
    return choice ? JSON.stringify(choice) : "";
  });
  return useMemo(() => {
    // Nothing is known to be lost until the room's members have loaded.
    if (!members) return { recipient: null, lost: null };
    const main = members.agents.find((agent) => agent.isDefault) ?? null;
    const choice = snapshot ? (JSON.parse(snapshot) as Choice) : null;
    const picked = choice && members.agents.find((agent) => agent.key === choice[0]);
    const several = members.agents.length > 1;
    if (!choice || (picked && !picked.handedOff)) {
      return { recipient: several ? (picked ?? main) : null, lost: null };
    }
    const why = picked ? "handed off its work" : "is no longer in this room";
    const now = main ? main.name : "the room's own agent";
    return {
      recipient: several ? main : null,
      lost: `${choice[1]} ${why}. Your messages go to ${now} now.`,
    };
  }, [members, snapshot]);
}

/**
 * The message with the chosen agent's tag in front, exactly as the "@" menu writes it, so it
 * takes the same path. What the person typed wins: a tag, an @Zof or a slash command is kept.
 */
export function addressMessage(
  draft: ReplyDraft,
  plainText: string,
  recipient: RoomAgent | null,
  tags: RoomTags,
): { draft: ReplyDraft; plainText: string } {
  const opening = draft.quotes.length > 0 ? draft.quotes[0]!.before : plainText;
  const typed = [...draft.quotes.map((quote) => quote.before), plainText].join("\n\n");
  if (
    !recipient ||
    recipient.isDefault ||
    isSlashCommandText(opening.trim()) ||
    startsWithRoomTag(opening, tags.agents) ||
    routedTagSpans(typed, tags).length > 0
  ) {
    return { draft, plainText };
  }
  const tagged = (text: string) => `@${recipient.name} ${text}`.trimEnd();
  const [first, ...rest] = draft.quotes;
  if (!first) return { draft, plainText: tagged(plainText) };
  return {
    draft: { ...draft, quotes: [{ ...first, before: tagged(first.before) }, ...rest] },
    plainText,
  };
}
