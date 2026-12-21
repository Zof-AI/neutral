// Which agents are changing each file of a shared room, as marks for its Files tree.

import type { FileTreeRowDecoration } from "@/components/file-tree/vendored";
import { type RoomChangeAuthor, type RoomChanges, shortAgentName } from "./roomChanges";
import { looksSecret } from "./secretPaths";

/** Two agents in one file: their work may conflict. */
const OVERLAP_COLOR = "var(--warning)";

export interface RoomPresence {
  /** The agents changing each file, by its path in the tree. */
  files: ReadonlyMap<string, readonly RoomChangeAuthor[]>;
}

/**
 * A room's changes as the tree rooted at `treeRoot` shows them. Both roots are absolute; a file
 * outside the tree, or a room folder that can't be compared, gets no mark rather than a wrong one.
 */
export function roomPresence(
  changes: RoomChanges | undefined,
  roomFolder: string | null,
  treeRoot: string | null,
): RoomPresence {
  const files = new Map<string, readonly RoomChangeAuthor[]>();
  if (!changes || !roomFolder || !treeRoot) return { files };
  const authors = new Map(changes.authors.map((author) => [author.key, author]));
  const folder = roomFolder.replace(/\/+$/, "");
  const root = treeRoot.replace(/\/+$/, "");
  for (const file of changes.files) {
    const path = `${folder}/${file.path}`;
    if (!path.startsWith(`${root}/`)) continue;
    const here = file.authors.flatMap(({ key }) => authors.get(key) ?? []);
    if (here.length > 0) files.set(path.slice(root.length + 1), here);
  }
  return { files };
}

const addedBy = ({ name, addedByName }: RoomChangeAuthor) =>
  addedByName ? `${name} (added by ${addedByName})` : name;

/** The mark for a tree row: a file's agents, or how many files change inside a closed folder. */
export function presenceDecoration(
  { files }: RoomPresence,
  row: { path: string; kind: string; isExpanded?: boolean },
): FileTreeRowDecoration | null {
  if (row.kind === "file") {
    const agents = files.get(row.path);
    if (!agents) return null;
    const text = agents.length > 1 ? `${agents.length} agents` : shortAgentName(agents[0]!.name);
    const title = `Being changed by ${agents.map(addedBy).join(" and ")}`;
    return agents.length > 1
      ? { text, title, parts: [{ text, color: OVERLAP_COLOR }] }
      : { text, title };
  }
  if (row.isExpanded) return null;
  const folder = row.path.endsWith("/") ? row.path : `${row.path}/`;
  const inside = [...files].filter(([path]) => path.startsWith(folder));
  if (inside.length === 0) return null;
  const agents = new Map(inside.flatMap(([, list]) => list.map((agent) => [agent.key, agent])));
  const overlap = inside.some(([, list]) => list.length > 1);
  const who =
    agents.size === 1 ? shortAgentName([...agents.values()][0]!.name) : `${agents.size} agents`;
  const text = `${who} · ${inside.length} ${inside.length === 1 ? "file" : "files"}`;
  const title = `Being changed inside by ${[...agents.values()].map(addedBy).join(", ")}`;
  return overlap ? { text, title, parts: [{ text, color: OVERLAP_COLOR }] } : { text, title };
}

/** A secret-looking file in a room's folder: the agents never get it, so the tree says so. */
export const NOT_SHARED: FileTreeRowDecoration = {
  text: "not shared",
  title: "Looks like a secret, so it's never copied to the room's agents, brought in or landed.",
};

/** The presence mark, else the not-shared mark for a secret-looking file. */
export function roomRowDecoration(
  presence: RoomPresence,
  row: { path: string; kind: string; isExpanded?: boolean },
): FileTreeRowDecoration | null {
  return (
    presenceDecoration(presence, row) ??
    (row.kind === "file" && looksSecret(row.path) ? NOT_SHARED : null)
  );
}
