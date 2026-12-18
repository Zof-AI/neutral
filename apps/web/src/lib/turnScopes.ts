import type { AnyBlock } from "./blocks";

export interface TurnScope {
  /** The chat item that lists the turn's changes. */
  turn: string;
  label: string;
}

/**
 * The turns the Changes tab offers beside all changes: the newest one, each other agent's
 * newest, and `current` when it is an earlier one.
 */
export function turnScopes(blocks: readonly AnyBlock[], current?: string): TurnScope[] {
  const turns = blocks.flatMap((block) =>
    block.type === "room_agent_changes" && block.ctx.itemId && !block.changes.withheld
      ? [{ turn: block.ctx.itemId, agent: block.changes.agentName }]
      : [],
  );
  const scopes: TurnScope[] = [];
  const seen = new Set<string | null>();
  for (const { turn, agent } of turns.toReversed()) {
    if (seen.has(agent)) continue;
    const newest = seen.size === 0;
    seen.add(agent);
    scopes.push({
      turn,
      label: newest
        ? agent
          ? `Last turn · ${agent}`
          : "Last turn"
        : `${agent ?? "Another agent"}'s last turn`,
    });
  }
  if (current !== undefined && !scopes.some((scope) => scope.turn === current)) {
    const agent = turns.find(({ turn }) => turn === current)?.agent;
    scopes.unshift({ turn: current, label: agent ? `This turn · ${agent}` : "This turn" });
  }
  return scopes;
}
