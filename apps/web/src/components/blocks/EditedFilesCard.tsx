import { useState } from "react";
import { ChevronDownIcon, FileDiffIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { DIFF_TONE_CLASS } from "./ToolCodePanel";

export interface EditedFile {
  path: string;
  added: number;
  removed: number;
}

const FIRST_ROWS = 3;

function splitPath(path: string): [folder: string, name: string] {
  const at = path.lastIndexOf("/") + 1;
  return [path.slice(0, at), path.slice(at)];
}

function LineCounts({ added, removed }: { added: number; removed: number }) {
  return (
    <span className="shrink-0 font-mono text-sm tabular-nums">
      <span className={DIFF_TONE_CLASS.added}>+{added}</span>{" "}
      <span className={DIFF_TONE_CLASS.removed}>−{removed}</span>
    </span>
  );
}

/** The files one turn edited, under its reply: a file or "View changes" opens their diff. */
export function EditedFilesCard({
  files,
  agentName,
  withheld,
  onView,
}: {
  files: readonly EditedFile[];
  /** Who edited them, in a room with several agents. */
  agentName?: string | null;
  /** Only counts: this person may not open the session's files, so nothing opens. */
  withheld?: { fileCount: number; added: number; removed: number } | null;
  onView: (path?: string) => void;
}) {
  const [showAll, setShowAll] = useState(false);
  const what = withheld
    ? `${withheld.fileCount} ${withheld.fileCount === 1 ? "file" : "files"}`
    : files.length === 1
      ? splitPath(files[0]!.path)[1]
      : `${files.length} files`;
  const title = agentName ? `${agentName} edited ${what}` : `Edited ${what}`;
  const hidden = files.length - FIRST_ROWS;
  const shown = showAll ? files : files.slice(0, FIRST_ROWS);
  return (
    <div
      role="group"
      aria-label={title}
      data-testid="edited-files-card"
      className="w-full max-w-[var(--chat-prose-width)] overflow-hidden rounded-xl border border-border bg-card text-card-foreground"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-3 py-2.5">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-muted text-muted-foreground">
          <FileDiffIcon aria-hidden className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="text-ui font-medium break-words">{title}</div>
          <LineCounts
            added={withheld ? withheld.added : files.reduce((sum, file) => sum + file.added, 0)}
            removed={
              withheld ? withheld.removed : files.reduce((sum, file) => sum + file.removed, 0)
            }
          />
        </div>
        {!withheld && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="mobile-touch-target shrink-0"
            onClick={() => onView()}
          >
            View changes
          </Button>
        )}
      </div>
      {withheld ? (
        <p className="border-t border-border px-3 py-2 text-ui text-muted-foreground">
          The owner hasn&apos;t shared this session&apos;s files with viewers.
        </p>
      ) : (
        <ul className="border-t border-border">
          {shown.map((file) => {
            const [folder, name] = splitPath(file.path);
            return (
              <li key={file.path}>
                <button
                  type="button"
                  title={file.path}
                  aria-label={`${file.path}, ${file.added} added, ${file.removed} removed`}
                  onClick={() => onView(file.path)}
                  className="mobile-touch-target flex w-full items-center gap-3 px-3 py-1.5 text-left text-ui outline-none hover:bg-muted focus-visible:bg-muted dark:hover:bg-muted/50 dark:focus-visible:bg-muted/50"
                >
                  <span className="flex min-w-0 flex-1">
                    {/* The folder gives way first, so the file's name stays readable. */}
                    <span className="min-w-0 shrink-[1000] truncate text-muted-foreground">
                      {folder}
                    </span>
                    <span className="min-w-0 truncate font-medium">{name}</span>
                  </span>
                  <LineCounts added={file.added} removed={file.removed} />
                </button>
              </li>
            );
          })}
        </ul>
      )}
      {hidden > 0 && (
        <button
          type="button"
          aria-expanded={showAll}
          onClick={() => setShowAll((value) => !value)}
          className="mobile-touch-target flex w-full items-center gap-1.5 border-t border-border bg-muted/50 px-3 py-2 text-left text-ui text-muted-foreground outline-none hover:text-foreground focus-visible:text-foreground focus-visible:underline"
        >
          {showAll ? "Show fewer files" : `Show ${hidden} more ${hidden === 1 ? "file" : "files"}`}
          <ChevronDownIcon
            aria-hidden
            className={cn("size-3.5 transition-transform", showAll && "rotate-180")}
          />
        </button>
      )}
    </div>
  );
}
