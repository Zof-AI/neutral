import { BRAIN_HARNESS_LABELS, capitalizeAgentName } from "@/lib/agentLabels";
import { ROOM_AGENT_TURN } from "@/lib/conversationItems";
import { agentRootName } from "@/lib/forkHarness";
import {
  NATIVE_CODING_AGENTS,
  nativeCodingAgentForAgentName,
  nativeCodingAgentForHarness,
  type NativeCodingAgentSpec,
} from "@/lib/nativeCodingAgents";
import type { Bubble } from "@/lib/renderItems";

/** Who wrote a run of assistant turns, as the transcript header shows it. */
export interface TurnAgent {
  key: string;
  name: string;
  /** Product name behind the agent, which picks the identity hue. */
  harnessName: string | null;
  icon: { name: string; harness: string | null };
  /** Native product key, so a turn its harness wrote reads as this agent. */
  nativeKey: string | null;
  /** The session's current model; turns don't record their own. */
  model: string | null;
}

export interface AgentRunMark {
  agent: TurnAgent;
  /** The previous run was another agent's, so the header opens with a divider. */
  switched: boolean;
}

/** Speakers with their own per-reply header, outside the session agent's runs. */
const OWN_HEADER_AGENTS = new Set(["zof", "claude-advisory"]);

/** A recorded agent string (agent name, harness, key or speaker name) as a native product. */
export function nativeSpecForRecordedAgent(raw: string): NativeCodingAgentSpec | undefined {
  return (
    nativeCodingAgentForAgentName(raw) ??
    nativeCodingAgentForHarness(raw) ??
    NATIVE_CODING_AGENTS.find((spec) => spec.key === raw || spec.displayName === raw)
  );
}

/** An agent name as people read it; kept here so the reply header stays free of the agent pages. */
function agentDisplayLabel(name: string): string {
  const root = agentRootName(name);
  return nativeCodingAgentForAgentName(root)?.displayName ?? capitalizeAgentName(root);
}

function specAgent(spec: NativeCodingAgentSpec): TurnAgent {
  return {
    key: spec.agentName,
    name: spec.displayName,
    harnessName: spec.displayName,
    icon: { name: spec.agentName, harness: spec.harness },
    nativeKey: spec.key,
    model: null,
  };
}

/** The session's bound agent, or ``null`` when the session names neither agent nor harness. */
export function sessionTurnAgent(
  session: { agentName: string | null; harness: string | null; model: string | null },
  harnessLabels: Record<string, string> = BRAIN_HARNESS_LABELS,
): TurnAgent | null {
  const { agentName, harness, model } = session;
  const spec = nativeCodingAgentForHarness(harness) ?? nativeCodingAgentForAgentName(agentName);
  const icon = { name: agentName ?? spec?.agentName ?? "", harness };
  if (spec) {
    // A stock native agent reads as its product; a custom one adds its own name.
    const custom = agentName !== null && nativeCodingAgentForAgentName(agentName) === undefined;
    return {
      key: agentName ?? spec.agentName,
      name: custom ? `${agentDisplayLabel(agentName)} · ${spec.displayName}` : spec.displayName,
      harnessName: spec.displayName,
      icon,
      nativeKey: spec.key,
      model,
    };
  }
  const display = agentName ? agentDisplayLabel(agentName) : null;
  const harnessName = harness ? (harnessLabels[harness] ?? null) : null;
  const name = display && harnessName ? `${display} · ${harnessName}` : (display ?? harnessName);
  if (name === null) return null;
  return { key: agentName ?? harness ?? name, name, harnessName, icon, nativeKey: null, model };
}

/**
 * Maps a turn's recorded agent to who wrote it. A turn its session's own harness wrote,
 * or one with no recognised agent, falls back to the session's agent.
 */
export function turnAgentResolver(
  session: TurnAgent | null,
): (recorded: string | undefined) => TurnAgent | null {
  return (recorded) => {
    const spec = recorded ? nativeSpecForRecordedAgent(recorded) : undefined;
    if (!spec || spec.key === session?.nativeKey) return session;
    return specAgent(spec);
  };
}

/** A room reply's own agent, named as the room names it so two of a kind read apart. */
function roomTurnAgent(bubble: Extract<Bubble, { kind: "assistant" }>): TurnAgent | null {
  const { roomAgent, agent } = bubble;
  const spec = agent !== undefined ? nativeSpecForRecordedAgent(agent) : undefined;
  if (!roomAgent || !spec) return null;
  const base = specAgent(spec);
  return roomAgent.name === base.name
    ? base
    : { ...base, key: `room:${roomAgent.key}`, name: roomAgent.name };
}

/** Bubble index → header for the first turn of each run by one agent. */
export function agentRunMarks(
  bubbles: readonly Bubble[],
  resolve: (recorded: string | undefined) => TurnAgent | null,
): Map<number, AgentRunMark> {
  const marks = new Map<number, AgentRunMark>();
  let previous: string | null = null;
  // Room members take turns by design, and Zof's notice marks a room's hand-off. The own
  // agent's live turn streams under its native id, so only a plain chat gets the divider.
  const inRoom = bubbles.some(
    (bubble) => bubble.kind === "assistant" && ROOM_AGENT_TURN.test(bubble.responseId),
  );
  bubbles.forEach((bubble, index) => {
    if (bubble.kind !== "assistant") return;
    if (bubble.agent !== undefined && OWN_HEADER_AGENTS.has(bubble.agent)) return;
    const agent = roomTurnAgent(bubble) ?? resolve(bubble.agent);
    if (agent === null || agent.key === previous) return;
    const switched = previous !== null && !inRoom;
    marks.set(index, { agent, switched });
    previous = agent.key;
  });
  return marks;
}
