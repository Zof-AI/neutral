// A shared room's Changes tab: every agent's unlanded work on the shared diff review, filtered
// by the agent that made it or the person who added that agent.

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import { Loader2Icon, Undo2Icon } from "lucide-react";
import { DiffReview } from "@/components/diff-review/DiffReview";
import { DiffContentLoader } from "@/components/diff-review/diffContentLoader";
import type { DiffReviewFileAction } from "@/components/diff-review/diffReviewFileAction";
import { type DiffReviewFile, reviewFile } from "@/components/diff-review/diffReviewModel";
import { createFileDiffComputer } from "@/components/diff-review/fileDiffComputation";
import { RoomAgentMark, RoomPersonInitials } from "@/components/RoomMembers";
import { RoomUndoDialog, type RoomUndoRequest } from "@/components/RoomUndoDialog";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useSavedWrapLines } from "@/hooks/useSavedWrapLines";
import { useFileViewPreference, writeFileViewPreference } from "@/lib/fileViewPreferences";
import { useFindSurface } from "@/lib/findRouting";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import {
  changePeople,
  fetchRoomFileText,
  filterAuthors,
  filterValue,
  MAX_UNDO_FILES,
  parseFilterValue,
  type RoomAuthorFilter,
  type RoomChangeAuthor,
  type RoomChanges,
  type RoomShownFile,
  shortAgentName,
  shownFiles,
  useRoomChanges,
} from "@/lib/roomChanges";
import { type RoomMembers, useRoomMembers } from "@/lib/roomMembers";

const EVERYONE: RoomAuthorFilter = { kind: "everyone" };
/** A read older than this says when it was: the room's computer is asleep. */
const OLD_READ_MS = 60_000;
const NO_CONTENTS = new Map();

const fileCount = (count: number) => `${count.toLocaleString()} ${count === 1 ? "file" : "files"}`;

export function RoomChangesReview({
  room,
  revealPath,
  active,
  toolbar,
}: {
  room: string;
  /** The file to scroll to. */
  revealPath?: string;
  /** False while mounted but hidden: nothing is read then. */
  active: boolean;
  /** Where the filter goes, in the row of the view around this one. */
  toolbar: HTMLElement | null;
}) {
  const members = useRoomMembers(room);
  const working = members?.agents.some((agent) => agent.status === "working") ?? false;
  const query = useRoomChanges(room, { enabled: active, working });
  const [filter, setFilter] = useState<RoomAuthorFilter>(EVERYONE);
  const [undoing, setUndoing] = useState<RoomUndoRequest | null>(null);
  const changes = query.data;

  if (!changes) {
    return query.isError ? (
      <div role="alert" className="flex flex-col items-center gap-2 px-6 py-8 text-center text-ui">
        <p className="text-muted-foreground">
          Couldn&apos;t read the agents&apos; changes. {query.error.message}
        </p>
        <Button type="button" variant="outline" size="sm" onClick={() => void query.refetch()}>
          Try again
        </Button>
      </div>
    ) : (
      <p className="flex items-center justify-center gap-2 px-6 py-8 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" aria-hidden />
        Loading changes…
      </p>
    );
  }
  // An agent or person with nothing left to show falls back to everyone.
  const applied = filterAuthors(changes.authors, filter).length > 0 ? filter : EVERYONE;
  const listed = shownFiles(changes, applied);
  const askToUndo = (author: RoomChangeAuthor, files: readonly RoomShownFile[]) =>
    setUndoing({
      author,
      files: files.map(({ path, shown }) => ({ path, change: shown.change })),
    });
  const one =
    applied.kind === "agent"
      ? changes.authors.find((author) => author.key === applied.key)
      : undefined;
  const undoAllBlocked = one ? undoBlocked(one, members, listed.length + one.more) : null;
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="room-changes-review">
      {toolbar &&
        active &&
        createPortal(
          <>
            <AuthorFilter changes={changes} filter={applied} onChange={setFilter} />
            <span className="min-w-0 flex-1 truncate text-muted-foreground">
              {undoAllBlocked ?? fileCount(listed.length)}
            </span>
            {one && listed.length > 0 && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="mobile-touch-target shrink-0 gap-1.5"
                disabled={undoAllBlocked !== null}
                aria-label={`Undo all of ${one.name}'s changes`}
                onClick={() => askToUndo(one, listed)}
              >
                <Undo2Icon aria-hidden />
                Undo all
              </Button>
            )}
          </>,
          toolbar,
        )}
      <RoomChangesNotes changes={changes} failed={query.isError} />
      <RoomDiff
        key={room}
        room={room}
        changes={changes}
        filter={applied}
        listedAt={query.dataUpdatedAt}
        revealPath={revealPath}
        active={active}
        members={members}
        onUndo={(author, file) => askToUndo(author, [file])}
      />
      {undoing && <RoomUndoDialog room={room} request={undoing} onClose={() => setUndoing(null)} />}
    </div>
  );
}

/** Why an agent's work can't go back right now, or null when it can. */
function undoBlocked(
  author: RoomChangeAuthor,
  members: RoomMembers | null,
  files: number,
): string | null {
  const agent = members?.agents.find((member) => member.key === author.key);
  if (!author.canUndo) return author.undoBlocked ?? "You can't undo this agent's work.";
  if (agent?.status === "working") return `Undo when ${author.name}'s turn ends`;
  if (files > MAX_UNDO_FILES) return `Over ${MAX_UNDO_FILES} files: undo them one by one`;
  return null;
}

function AuthorFilter({
  changes,
  filter,
  onChange,
}: {
  changes: RoomChanges;
  filter: RoomAuthorFilter;
  onChange: (filter: RoomAuthorFilter) => void;
}) {
  const people = changePeople(changes.authors);
  return (
    <Select
      value={filterValue(filter)}
      onValueChange={(value) => onChange(parseFilterValue(value))}
    >
      <SelectTrigger
        size="sm"
        aria-label="Show changes by"
        data-testid="room-changes-author"
        className="max-w-60 max-md:h-11"
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="everyone">Everyone</SelectItem>
        {changes.authors.length > 0 && (
          <SelectGroup>
            <SelectLabel>Agents</SelectLabel>
            {changes.authors.map((author) => (
              <SelectItem key={author.key} value={`agent:${author.key}`}>
                <RoomAgentMark harness={author.harness} className="size-4" />
                <span className="truncate">{author.name}</span>
              </SelectItem>
            ))}
          </SelectGroup>
        )}
        {people.length > 0 && (
          <SelectGroup>
            <SelectLabel>People&apos;s agents</SelectLabel>
            {people.map((person) => (
              <SelectItem key={person.id} value={`person:${person.id}`}>
                <RoomPersonInitials id={person.id} name={person.name} className="size-4" />
                <span className="truncate">{person.name}</span>
              </SelectItem>
            ))}
          </SelectGroup>
        )}
      </SelectContent>
    </Select>
  );
}

/** What the list can't show: agents that couldn't be read, long lists, and an old read. */
function RoomChangesNotes({ changes, failed }: { changes: RoomChanges; failed: boolean }) {
  const asOf = changes.asOf ? new Date(changes.asOf) : null;
  const old = asOf !== null && Date.now() - asOf.getTime() > OLD_READ_MS;
  const notes = [
    ...changes.unavailable.map(({ name, reason }) => `${name}: ${reason}`),
    ...changes.authors
      .filter((author) => author.more > 0)
      .map((author) => `${author.name}: ${fileCount(author.more)} more not listed.`),
    ...(old || failed
      ? [`As of ${asOf ? formatMessageTimestamp(asOf.getTime() / 1000) : "the last read"}.`]
      : []),
  ];
  if (notes.length === 0) return null;
  return (
    <ul
      role="status"
      className="shrink-0 border-b border-border px-3 py-1.5 text-sm text-muted-foreground"
      data-testid="room-changes-notes"
    >
      {notes.map((note) => (
        <li key={note}>{note}</li>
      ))}
    </ul>
  );
}

function RoomDiff({
  room,
  changes,
  filter,
  listedAt,
  revealPath,
  active,
  members,
  onUndo,
}: {
  room: string;
  changes: RoomChanges;
  filter: RoomAuthorFilter;
  listedAt: number;
  revealPath?: string;
  active: boolean;
  members: RoomMembers | null;
  onUndo: (author: RoomChangeAuthor, file: RoomShownFile) => void;
}) {
  const layout = useFileViewPreference("diffLayout");
  const ignoreWhitespace = useFileViewPreference("hideWhitespace");
  const [wrapLines, changeWrapLines] = useSavedWrapLines();
  const [findOpen, setFindOpen] = useState(false);
  const [findFocusRequest, setFindFocusRequest] = useState(0);
  const shell = useRef<HTMLDivElement>(null);
  const isFindActive = useCallback(
    () => shell.current?.contains(document.activeElement) ?? false,
    [],
  );
  useFindSurface({
    isActive: isFindActive,
    openFind: () => {
      setFindOpen(true);
      setFindFocusRequest((request) => request + 1);
    },
  });

  const listed = useMemo(() => shownFiles(changes, filter), [changes, filter]);
  const names = useMemo(
    () => new Map(changes.authors.map((author) => [author.key, author])),
    [changes.authors],
  );
  const files = useMemo(
    () =>
      listed.map(({ path, shown, others }) => {
        // Short, so a file's name keeps its room in a narrow header; the filter has full names.
        const [by, ...also] = [shown.key, ...others].map((key) =>
          shortAgentName(names.get(key)?.name ?? key),
        );
        return {
          ...reviewFile(path, shown.change, {
            additions: shown.additions,
            deletions: shown.deletions,
            isBinary: shown.additions === null && shown.deletions === null,
          }),
          notes: [also.length > 0 ? `${by}, also ${also.join(", ")}` : by!],
        };
      }),
    [listed, names],
  );

  const fileActions = (file: DiffReviewFile): DiffReviewFileAction[] => {
    const row = listed.find(({ path }) => path === file.path);
    const author = row && names.get(row.shown.key);
    if (!row || !author) return [];
    const blocked = undoBlocked(author, members, 1);
    return [
      {
        id: "undo",
        label: `Undo ${author.name}'s changes…`,
        icon: Undo2Icon,
        ...(blocked ? { disabledReason: blocked } : {}),
        run: () => onUndo(author, row),
      },
    ];
  };

  // Which agent's version each path loads; read as each request starts.
  const shownAuthor = useRef(new Map<string, string>());
  shownAuthor.current = new Map(listed.map(({ path, shown }) => [path, shown.key]));
  const initialWhitespace = useRef(ignoreWhitespace);
  const [loader, setLoader] = useState<DiffContentLoader | null>(null);
  useEffect(() => {
    const created = new DiffContentLoader({
      computer: createFileDiffComputer(),
      ignoreWhitespace: initialWhitespace.current,
      fetchText: (path, { signal }) =>
        fetchRoomFileText(room, shownAuthor.current.get(path) ?? "", path, signal),
    });
    setLoader(created);
    return () => created.dispose();
  }, [room]);
  useEffect(() => loader?.setIgnoreWhitespace(ignoreWhitespace), [loader, ignoreWhitespace]);
  // Also after a read that changed nothing, so files that failed to load are tried again.
  useEffect(() => {
    loader?.setFiles(
      listed
        .filter(({ shown }) => shown.additions !== null || shown.deletions !== null)
        .map(({ path, shown }) => ({ path, fingerprint: `${shown.key}:${shown.version}` })),
      revealPath,
    );
  }, [loader, listed, revealPath, listedAt]);
  useEffect(() => loader?.setPaused(!active), [loader, active]);
  const contents = useSyncExternalStore(
    (listener) => loader?.subscribe(listener) ?? (() => {}),
    () => loader?.contents ?? NO_CONTENTS,
  );

  return (
    <div ref={shell} className="min-h-0 flex-1">
      <DiffReview
        diagnosticsView="working_copy"
        files={files}
        contents={contents}
        onRetry={(path) => loader?.retry(path)}
        revealPath={revealPath}
        layout={layout}
        onLayoutChange={(next) => writeFileViewPreference("diffLayout", next)}
        wrapLines={wrapLines}
        onWrapLinesChange={changeWrapLines}
        ignoreWhitespace={ignoreWhitespace}
        onIgnoreWhitespaceChange={(hide) => writeFileViewPreference("hideWhitespace", hide)}
        commandHeading="Changes"
        commandsActive={active}
        findOpen={findOpen}
        findFocusRequest={findFocusRequest}
        onFindClose={() => setFindOpen(false)}
        onRenderedFilesChange={(paths) => loader?.prioritize(...paths)}
        emptyMessage="Files the room's agents change appear here until they land."
        fileActions={fileActions}
        reviewScope={`room:${room}`}
      />
    </div>
  );
}
