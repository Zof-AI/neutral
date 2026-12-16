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
  /** The closest name in the room, if any is close, and the same text addressed to it. */
  closest: { name: string; text: string } | null;
}

/** The name a message opens by addressing when no agent, person or Zof in the room has it. */
export function unknownOpeningName(text: string, members: RoomMembers): UnknownName | null {
  const match = OPENING_NAME.exec(text);
  if (!match || openingRoomTag(text, members.agents)) return null;
  const after = text.slice(match[0].length);
  if (DECORATED_CODE.test(after)) return null;
  const typed = match[1]!;
  const people = members.people.flatMap(({ name, id }) => [name, id]);
  if (people.some((person) => addresses(text, typed, person))) return null;
  const agents = members.agents.filter((agent) => !agent.handedOff).map((agent) => agent.name);
  const close = closestName(typed.toLowerCase(), [...agents, "Zof", ...people]);
  if (!close) return { name: typed, closest: null };
  return { name: typed, closest: { name: close.name, text: readdressed(typed, after, close) } };
}

/** Ids are often e-mail addresses, and people are called by their first name too. */
function addresses(text: string, typed: string, person: string): boolean {
  const said = text.trimStart().slice(1).toLowerCase();
  const full = person.toLowerCase();
  if (said.startsWith(full) && !/^[\p{L}\p{N}]/u.test(said.slice(full.length))) return true;
  const parts = [person.split("@")[0]!, person.split(/\s+/)[0]!];
  return parts.some((part) => part.toLowerCase() === typed.toLowerCase());
}

interface Close {
  name: string;
  /** Which of the name's words it was, or -1 for the whole name. */
  word: number;
  /** How many of the typed letters are the name; the rest is the person's message. */
  length: number;
}

const wordsOf = (name: string) => name.split(/[\s·]+/).filter(Boolean);

function closestName(typed: string, names: string[]): Close | null {
  let best: (Close & { score: number }) | null = null;
  for (const name of names) {
    // An agent called "Claude Code · Menu finisher" is close to "@Menu" too.
    for (const [index, part] of [name, ...wordsOf(name)].entries()) {
      const word = part.toLowerCase();
      // More text right behind the name, as in "@codex-fix" or "@codex修复".
      const runsOn = typed.startsWith(word) && /^[^a-z0-9]/.test(typed.slice(word.length));
      const starts = runsOn || word.startsWith(typed);
      const distance = starts ? 0 : editDistance(word, typed);
      // Two slips at most, and never most of a short word.
      if (!starts && (distance > 2 || distance * 2 >= typed.length)) continue;
      // A name's opening word counts more than a later one: "@Codx" is Codex, not Claude Code.
      const score = distance * 100 + (index > 1 ? 20 : 0) + Math.abs(word.length - typed.length);
      if (best && score >= best.score) continue;
      best = { name, word: index - 1, length: runsOn ? word.length : typed.length, score };
    }
  }
  return best;
}

/** The message with the right name in front. Only what surely was the name is taken out. */
function readdressed(typed: string, after: string, { name, word, length }: Close): string {
  let rest = typed.slice(length).replace(/^[-_]+/, "") + after;
  if (length === typed.length) {
    // The other words of the name they meant, e.g. "Arden" in "@Leyla Arden look".
    for (const next of wordsOf(name).slice(Math.max(word, 0) + 1)) {
      const said = /^\s+([\p{L}\p{N}_-]+)(?![\p{L}\p{N}_-])/u.exec(rest);
      if (said?.[1] !== next) break;
      rest = rest.slice(said[0].length);
    }
  }
  rest = rest.replace(/^[,:;.!?]?[ \t]*/, "");
  if (rest.trim() === "") return `@${name}`;
  return rest.startsWith("\n") ? `@${name}${rest}` : `@${name}, ${rest}`;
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
