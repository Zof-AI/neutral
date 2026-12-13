import type { RoomWorkPaths } from "./roomMembers";
import { taggedAgentTurns, type RoomTagAgent } from "./roomTags";

// A file (`web/src/pay.ts`, `pay.ts`) or a folder ending in a slash (`web/src/`).
const PATH_MENTION =
  /(?:^|[\s`'"(])((?:[\w.-]+\/)*[\w-][\w.-]*\.[A-Za-z0-9]+|(?:[\w.-]+\/)+)(?=$|[\s`'"),:;!?.])/g;

function mentionedPaths(text: string): string[] {
  return [...text.matchAll(PATH_MENTION)].map((match) => match[1]!);
}

/** What a changed *path* has to do with a *mention*: the file itself, or a folder holding it. */
function overlap(mention: string, path: string): string | null {
  if (mention.endsWith("/")) {
    const folder = mention.replace(/\/+$/, "");
    return path.startsWith(`${folder}/`) ? `files in ${folder}` : null;
  }
  if (path === mention) return path;
  if (!mention.includes("/") && path.split("/").at(-1) === mention) return path;
  return null;
}

/**
 * A heads-up when a tag sends an agent into a path another agent in the room is
 * changing, e.g. "Claude Code is already changing web/src/pay.ts.", else null. It
 * only knows the paths a message names, so it never blocks sending.
 */
export function overlapWarning(
  text: string,
  agents: readonly RoomTagAgent[],
  paths: RoomWorkPaths,
): string | null {
  const names = new Map(agents.map((agent) => [agent.key, agent.name]));
  for (const turn of taggedAgentTurns(text, agents)) {
    for (const mention of mentionedPaths(turn.text)) {
      for (const [key, changed] of Object.entries(paths)) {
        if (key === turn.key || !names.has(key)) continue;
        const hit = changed.map((path) => overlap(mention, path)).find((found) => found);
        if (hit) return `${names.get(key)} is already changing ${hit}.`;
      }
    }
  }
  return null;
}
