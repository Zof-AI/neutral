import remarkParse from "remark-parse";
import { unified } from "unified";
import { sentMarkerRanges } from "./composerMentions";
import { NATIVE_CODING_AGENTS, nativeCodingAgentForHarness } from "./nativeCodingAgents";

/** The server's `ADDRESS` (zof_neutral/server/zof_workspace_answers.py): Zof hears a leading @zof. */
export const ZOF_ADDRESS = /^\s*@zof(?=[\s,:!?]|$)/i;
/** The server's `MENTION`: an @zof anywhere, but not inside an email address or a domain. */
const ZOF_MENTION_RE = /(?<![\p{L}\p{N}_@.])@zof(?=[\s,:!?]|\.(?:\s|$)|$)/iu;
/** The server's `_AGENT_ADDRESS` (zof_speaker.py): a leading tag naming a native agent. */
const AGENT_ADDRESS = /^\s*@([a-z][a-z0-9]*?)(?:[ -]?code)?(?=[\s,:!?.]|$)/i;
/** The server's `_CHECK_INTENT` (neutral_rooms.py): a Zof turn that asks for a test. */
const CHECK_INTENT =
  /\b(?:re-?test(?:ing)?|tests?|testing|check|verify|charges?d? twice|double[- ]charge)\b/i;

/** Whether an "@" at `at` starts the message. */
export function atMessageStart(text: string, at: number): boolean {
  return text.slice(0, at).trim() === "";
}

/** Where a leading @Zof sits in `text`, or null when Zof isn't addressed. */
export function leadingZofAddress(text: string): { start: number; end: number } | null {
  const match = ZOF_ADDRESS.exec(text);
  if (!match) return null;
  const end = match[0].length;
  return { start: end - "@zof".length, end };
}

export interface RoomTagAgent {
  key: string;
  name: string;
  harness: string;
  /** The session's own agent, which /members lists in every native session. */
  isDefault?: boolean;
}

/** What the server routes tags by for one session. */
export interface RoomTags {
  /** The server says Zof answers here. */
  zof: boolean;
  /** The session runs a native coding agent; Zof's direct path needs one. */
  native: boolean;
  agents: readonly RoomTagAgent[];
}

export interface RoomTagSpan {
  start: number;
  end: number;
  kind: "zof" | "agent";
  harness?: string;
}

interface Alias {
  name: string;
  kind: "zof" | "agent" | "absent";
  key?: string;
  harness?: string;
}

function nativeNames(harness: string): string[] {
  const native = nativeCodingAgentForHarness(harness);
  if (!native) return [];
  const first = native.displayName.split(" ")[0]!;
  return [native.key, first, `${native.key}-code`, `${native.key}code`];
}

// Mirrors `_aliases` in zof_neutral/server/neutral_rooms.py: every tag the room understands, longest first.
function aliasesOf(agents: readonly RoomTagAgent[]): Alias[] {
  const aliases: Alias[] = [{ name: "Zof", kind: "zof" }];
  const present = new Set(agents.map((agent) => agent.harness));
  for (const agent of agents) {
    const names = new Set([agent.name, agent.key]);
    // The server shows a named agent as "<kind> · <name>"; it never takes its kind's own tags.
    const label = agent.name.split(" · ")[1];
    if (label) {
      names.add(label);
      // Not with a space: "Claude-Code review" would take "@claude-code review this".
      if (!label.includes(" ")) names.add(`${agent.name.split(" ")[0]}-${label}`);
    } else if (!/^\d+$/.test(agent.key.split("-").at(-1)!)) {
      for (const name of nativeNames(agent.harness)) names.add(name);
    }
    for (const name of names) {
      aliases.push({ name, kind: "agent", key: agent.key, harness: agent.harness });
    }
  }
  for (const native of NATIVE_CODING_AGENTS) {
    if (present.has(native.harness)) continue;
    for (const name of new Set([native.displayName, ...nativeNames(native.harness)])) {
      aliases.push({ name, kind: "absent" });
    }
  }
  return aliases.sort((a, b) => b.name.length - a.name.length);
}

const TAG_END = " \t\n,:;!?.";

function tagAt(text: string, at: number, aliases: Alias[]): { alias: Alias; end: number } | null {
  if (text[at] !== "@") return null;
  for (const alias of aliases) {
    const end = at + 1 + alias.name.length;
    if (text.slice(at + 1, end).toLowerCase() !== alias.name.toLowerCase()) continue;
    if (end === text.length || TAG_END.includes(text[end]!)) return { alias, end };
  }
  return null;
}

interface Turn {
  alias: Alias;
  start: number;
  end: number;
  text: string;
}

// Mirrors `split_turns`: a tag that starts the message, then each one that starts a sentence.
function splitTurns(text: string, agents: readonly RoomTagAgent[]): Turn[] {
  const aliases = aliasesOf(agents);
  const start = text.length - text.trimStart().length;
  const first = tagAt(text, start, aliases);
  if (!first) return [];
  const cuts = [{ at: start, ...first }];
  for (let at = text.indexOf("@", start + 1); at >= 0; at = text.indexOf("@", at + 1)) {
    const before = text.slice(0, at).replace(/[ \t]+$/, "");
    if (!before || !".!?\n".includes(before.at(-1)!)) continue;
    const tag = tagAt(text, at, aliases);
    if (tag) cuts.push({ at, ...tag });
  }
  return cuts.map((cut, index) => ({
    alias: cut.alias,
    start: cut.at,
    end: cut.end,
    text: text.slice(cut.at, cuts[index + 1]?.at ?? text.length).trim(),
  }));
}

/** The tag a message opens with, if the server knows it, even for an agent that isn't here. */
export function openingRoomTag(
  text: string,
  agents: readonly RoomTagAgent[],
): { kind: "zof" | "agent" | "absent"; tag: string; rest: string } | null {
  const start = text.length - text.trimStart().length;
  const found = tagAt(text, start, aliasesOf(agents));
  if (!found) return null;
  return { kind: found.alias.kind, tag: text.slice(start, found.end), rest: text.slice(found.end) };
}

/** The agents a message's tags send work to, each with its part of the message. */
export function taggedAgentTurns(
  text: string,
  agents: readonly RoomTagAgent[],
): { key: string; text: string }[] {
  return splitTurns(text, agents).flatMap((turn) =>
    turn.alias.kind === "agent" && turn.alias.key ? [{ key: turn.alias.key, text: turn.text }] : [],
  );
}

// Mirrors `plan_turns`: the turns a room with added agents routes itself, else null.
function planTurns(text: string, agents: readonly RoomTagAgent[]): Turn[] | null {
  if (!agents.some((agent) => !agent.isDefault)) return null;
  const turns = splitTurns(text, agents);
  if (turns.length === 0) return null;
  if (turns.length === 1) {
    const only = turns[0]!.alias;
    const defaultKey = agents.find((agent) => agent.isDefault)?.key;
    if (only.kind === "absent") return null;
    if (only.kind === "agent" && defaultKey !== undefined && only.key === defaultKey) return null;
    if (only.kind === "zof" && !CHECK_INTENT.test(turns[0]!.text)) return null;
  }
  return turns;
}

// Mirrors `_tagged_agent`: whether the message starts by tagging a native agent.
function startsWithAgentTag(text: string): boolean {
  const match = AGENT_ADDRESS.exec(text);
  if (!match || ZOF_ADDRESS.test(text)) return false;
  const tag = match[1]!.toLowerCase();
  return NATIVE_CODING_AGENTS.some((agent) =>
    [agent.key, agent.displayName.split(" ")[0]!].some((name) => name.toLowerCase() === tag),
  );
}

/**
 * The tags the server routes in a sent message: the room's own turns when it has added agents
 * (`plan_turns`), else Zof's direct path (`direct_question`), which hears a leading @zof or the
 * first @zof anywhere unless the message starts by tagging an agent.
 */
export function routedTagSpans(text: string, tags: RoomTags): RoomTagSpan[] {
  const turns = planTurns(text, tags.agents);
  if (turns) {
    return turns.flatMap((turn): RoomTagSpan[] => {
      if (turn.alias.kind === "agent") {
        return [{ start: turn.start, end: turn.end, kind: "agent", harness: turn.alias.harness }];
      }
      return turn.alias.kind === "zof" && tags.zof
        ? [{ start: turn.start, end: turn.end, kind: "zof" }]
        : [];
    });
  }
  if (!tags.native || !tags.zof) return [];
  const address = leadingZofAddress(text);
  if (address) return [{ ...address, kind: "zof" }];
  if (startsWithAgentTag(text)) return [];
  const mention = ZOF_MENTION_RE.exec(text);
  return mention ? [{ start: mention.index, end: mention.index + 4, kind: "zof" }] : [];
}

/** Whether an @Zof put in place of `text[start, end)` would reach Zof. */
export function zofRoutesAt(text: string, start: number, end: number, tags: RoomTags): boolean {
  const drafted = `${text.slice(0, start)}@Zof ${text.slice(end)}`;
  return routedTagSpans(drafted, tags).some((span) => span.kind === "zof" && span.start === start);
}

const markdown = unified().use(remarkParse);

interface MarkdownNode {
  type: string;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: MarkdownNode[];
}

/** Offsets of code spans and blocks (fenced or indented), where a chip can't render. */
function codeRanges(text: string): [number, number][] {
  const ranges: [number, number][] = [];
  const visit = (node: MarkdownNode) => {
    if (node.type === "code" || node.type === "inlineCode") {
      const { start, end } = node.position ?? {};
      if (start?.offset !== undefined && end?.offset !== undefined) {
        ranges.push([start.offset, end.offset]);
      }
      return;
    }
    node.children?.forEach(visit);
  };
  visit(markdown.parse(text));
  return ranges;
}

/** The routed tags that render as chips: none inside code or a session or file marker. */
export function chipSpans(text: string, tags: RoomTags): RoomTagSpan[] {
  const spans = routedTagSpans(text, tags);
  if (spans.length === 0) return spans;
  const blocked = [...codeRanges(text), ...sentMarkerRanges(text)];
  return spans.filter((span) => !blocked.some(([from, to]) => span.start < to && span.end > from));
}
