import {
  ArrowRightLeftIcon,
  CheckIcon,
  GitMergeIcon,
  Loader2Icon,
  type LucideIcon,
  PencilIcon,
  TriangleAlertIcon,
  Undo2Icon,
} from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { RoomAgentMark } from "@/components/RoomMembers";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import {
  activityDetail,
  activitySentence,
  type RoomActivityEntry,
  type RoomActivityKind,
  useRoomActivity,
} from "@/lib/roomActivity";
import { cn } from "@/lib/utils";

const ICONS: Record<RoomActivityKind, LucideIcon> = {
  changed: PencilIcon,
  conflict: TriangleAlertIcon,
  conflict_cleared: CheckIcon,
  landed: GitMergeIcon,
  land_stopped: TriangleAlertIcon,
  handed_off: ArrowRightLeftIcon,
  undone: Undo2Icon,
};
const SHOWN_FILES = 3;

/** Who changed what in the room, and when it landed, conflicted or changed hands. */
export function RoomActivityFeed({ room, active }: { room: string; active: boolean }) {
  const feed = useRoomActivity(room, active);
  const pages = feed.data?.pages;
  if (!pages) {
    return feed.isError ? (
      <div role="alert" className="flex flex-col items-center gap-2 px-6 py-8 text-center text-ui">
        <p className="text-muted-foreground">
          Couldn&apos;t read the room&apos;s activity. {feed.error.message}
        </p>
        <Button type="button" variant="outline" size="sm" onClick={() => void feed.refetch()}>
          Try again
        </Button>
      </div>
    ) : (
      <p className="flex items-center justify-center gap-2 px-6 py-8 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" aria-hidden />
        Loading activity…
      </p>
    );
  }
  // A new event moves every page along, so an entry can be in two of them for a moment.
  const entries = [
    ...new Map(pages.flatMap((page) => page.entries).map((entry) => [entry.id, entry])).values(),
  ];
  return (
    <div className="min-h-0 flex-1 overflow-y-auto" data-testid="room-activity">
      {entries.length === 0 && !feed.hasNextPage && (
        <p className="px-6 py-8 text-center text-ui text-muted-foreground">
          Nothing yet. Changes, landings and hand-offs appear here.
        </p>
      )}
      <ol aria-label="Room activity">
        {entries.map((entry) => (
          <ActivityRow key={entry.id} entry={entry} />
        ))}
      </ol>
      {feed.hasNextPage && (
        <div className="flex justify-center p-3">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="mobile-touch-target"
            disabled={feed.isFetchingNextPage}
            onClick={() => void feed.fetchNextPage()}
          >
            {feed.isFetchingNextPage ? "Loading…" : "Show older"}
          </Button>
        </div>
      )}
    </div>
  );
}

function ActivityRow({ entry }: { entry: RoomActivityEntry }) {
  const [open, setOpen] = useState(false);
  const Icon = ICONS[entry.kind];
  const detail = activityDetail(entry);
  const harness = entry.kind === "changed" ? entry.agents[0]?.harness : undefined;
  const shown = open ? entry.files : entry.files.slice(0, SHOWN_FILES);
  const hidden = entry.files.length - shown.length;
  return (
    <li className="flex gap-2.5 border-b border-border px-3 py-2.5 text-ui">
      <span className="mt-0.5 flex size-4 shrink-0 items-center justify-center">
        {harness ? (
          <RoomAgentMark harness={harness} className="size-4" />
        ) : (
          <Icon
            aria-hidden
            className={cn(
              "size-4",
              entry.kind === "conflict" ? "text-warning" : "text-muted-foreground",
            )}
          />
        )}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline gap-2">
          <p className="min-w-0 flex-1 break-words text-foreground">{activitySentence(entry)}</p>
          <time
            dateTime={new Date(entry.at * 1000).toISOString()}
            className="shrink-0 text-sm text-muted-foreground tabular-nums"
          >
            {formatMessageTimestamp(entry.at)}
          </time>
        </div>
        {detail && <p className="text-sm text-muted-foreground">{detail}</p>}
        {shown.length > 0 && (
          <ul className="mt-1 font-mono text-sm text-muted-foreground">
            {shown.map((file) => (
              <li key={file.path} className="flex gap-2">
                <span className="min-w-0 truncate" title={file.path}>
                  {file.path}
                </span>
                {(file.additions !== null || file.deletions !== null) && (
                  <span className="shrink-0 tabular-nums">
                    +{file.additions ?? 0} −{file.deletions ?? 0}
                  </span>
                )}
              </li>
            ))}
            {open && entry.moreFiles > 0 && <li>and {entry.moreFiles.toLocaleString()} more</li>}
          </ul>
        )}
        {(hidden > 0 || open) && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-expanded={open}
            className="mobile-touch-target -ml-2 h-7 px-2 text-sm text-muted-foreground"
            onClick={() => setOpen(!open)}
          >
            {open ? "Show fewer" : `Show ${(hidden + entry.moreFiles).toLocaleString()} more`}
          </Button>
        )}
      </div>
    </li>
  );
}
