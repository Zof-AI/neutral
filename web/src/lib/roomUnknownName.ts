import type { RoomMembers } from "./roomMembers";
import { openingRoomTag } from "./roomTags";

// Mirrors `neutral_room_names.py`: a name ends like a tag does, so "@types/node",
// "@app.route(...)" and an e-mail address aren't names.
const OPENING_NAME = /^\s*@([\p{L}\p{N}][\p{L}\p{N}_-]{0,47})(?=[\s,:;!?]|\.(?:\s|$)|$)/u;
// A pasted decorator or annotation stands alone on its line, above the code it belongs to.
const DECORATED_CODE =
  /^[ \t]*\n\s*(?:@|(?:async|def|class|public|private|protected|static|final|abstract|export|function|const|fun|fn|pub|interface|enum|struct|void)\b)/;

export interface UnknownName {
  /** As typed, without the "@". */
  name: string;
  /** The closest name in the room, if any is close. */
  closest: string | null;
}

/** The name a message opens by addressing when no agent, person or Zof in the room has it. */
export function unknownOpeningName(text: string, members: RoomMembers): UnknownName | null {
  const match = OPENING_NAME.exec(text);
  if (!match || openingRoomTag(text, members.agents)) return null;
  if (DECORATED_CODE.test(text.slice(match[0].length))) return null;
  const typed = match[1]!.toLowerCase();
  const people = members.people.flatMap(({ name, id }) => [name, id]);
  const known = people.flatMap((person) => [
    person,
    person.split("@")[0]!,
    person.split(/\s+/)[0]!,
  ]);
  if (known.some((person) => person.toLowerCase() === typed)) return null;
  const agents = members.agents.filter((agent) => !agent.handedOff).map((agent) => agent.name);
  return { name: match[1]!, closest: closestName(typed, [...agents, "Zof", ...people]) };
}

function closestName(typed: string, names: string[]): string | null {
  let best: { name: string; score: number } | null = null;
  for (const name of names) {
    // An agent called "Claude Code · Menu finisher" is close to "@Menu" too.
    const words = [name, ...name.split(/[\s·]+/)].map((part) => part.toLowerCase());
    for (const [index, word] of words.entries()) {
      if (!word) continue;
      const starts = word.startsWith(typed) || typed.startsWith(word);
      const distance = starts ? 0 : editDistance(word, typed);
      // Two slips at most, and never most of a short word.
      if (!starts && (distance > 2 || distance * 2 >= typed.length)) continue;
      // A name's opening word counts more than a later one: "@Codx" is Codex, not Claude Code.
      const score = distance * 100 + (index > 1 ? 20 : 0) + Math.abs(word.length - typed.length);
      if (!best || score < best.score) best = { name, score };
    }
  }
  return best?.name ?? null;
}

function editDistance(a: string, b: string): number {
  let previous = Array.from({ length: b.length + 1 }, (_, index) => index);
  for (let i = 1; i <= a.length; i += 1) {
    const row = [i];
    for (let j = 1; j <= b.length; j += 1) {
      const swap = previous[j - 1]! + (a[i - 1] === b[j - 1] ? 0 : 1);
      row.push(Math.min(previous[j]! + 1, row[j - 1]! + 1, swap));
    }
    previous = row;
  }
  return previous[b.length]!;
}

/** The text with the name it opens with replaced by *name*, as a tag. */
export function renameOpening(text: string, name: string): string {
  return text.replace(
    /^(\s*)@[\p{L}\p{N}_-]+[,:;.!?]?/u,
    (_all, space: string) => `${space}@${name},`,
  );
}
