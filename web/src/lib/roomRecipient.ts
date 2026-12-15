import { useMemo, useSyncExternalStore } from "react";
import { isSlashCommandText } from "@/components/SlashCommandMenu";
import { getCurrentUserId } from "./identity";
import type { ReplyDraft } from "./replyDraft";
import type { RoomAgent, RoomMembers } from "./roomMembers";
import { routedTagSpans, startsWithRoomTag, type RoomTags } from "./roomTags";

const STORAGE_KEY = "zof-neutral:room-recipients";
// Oldest choices drop out, so rooms nobody opens again don't pile up in storage.
const MAX_ROOMS = 100;

const listeners = new Set<() => void>();
// This tab's choices while storage refuses to save them, so picking still works.
let unsaved: Record<string, string> = {};

// Two people can share a browser, so each has their own choice.
const choiceKey = (room: string) => `${getCurrentUserId() ?? ""}|${room}`;

function saved(): Record<string, string> {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "{}");
    if (value === null || typeof value !== "object" || Array.isArray(value)) return {};
    return Object.fromEntries(
      Object.entries(value).filter(
        (entry): entry is [string, string] => typeof entry[1] === "string",
      ),
    );
  } catch {
    return {};
  }
}

/** Send this room's untagged messages to *agentKey* until the person picks another. */
export function pickRoomRecipient(room: string, agentKey: string): void {
  const key = choiceKey(room);
  const { [key]: _previous, ...others } = saved();
  const next = Object.fromEntries([...Object.entries(others), [key, agentKey]].slice(-MAX_ROOMS));
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    unsaved = {};
  } catch {
    unsaved = { ...unsaved, [key]: agentKey };
  }
  listeners.forEach((listener) => listener());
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

/**
 * Who the next untagged message goes to: the person's choice while that agent takes messages,
 * else the room's own agent. Null where there is nobody to choose between.
 */
export function useRoomRecipient(
  room: string | null | undefined,
  members: RoomMembers | null,
): RoomAgent | null {
  const chosen = useSyncExternalStore(subscribe, () => {
    if (!room) return undefined;
    const key = choiceKey(room);
    return unsaved[key] ?? saved()[key];
  });
  return useMemo(() => {
    const agents = members?.agents ?? [];
    if (agents.length < 2) return null;
    return (
      agents.find((agent) => agent.key === chosen && !agent.handedOff) ??
      agents.find((agent) => agent.isDefault) ??
      null
    );
  }, [members, chosen]);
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
