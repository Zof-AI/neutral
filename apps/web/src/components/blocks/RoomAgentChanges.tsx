import { useState } from "react";
import { ChevronDownIcon, FileTextIcon } from "lucide-react";
import type { RoomAgentChanges, RoomAgentFileChange } from "@/lib/conversationItems";
import { cn } from "@/lib/utils";
import { DIFF_TONE_CLASS } from "./ToolCodePanel";

/** The lines a patch adds, without their ``+`` marks. */
export function addedPatchLines(patch: string): string {
  return patch
    .split("\n")
    .filter((line) => line.startsWith("+") && !line.startsWith("+++"))
    .map((line) => line.slice(1))
    .join("\n");
}

/** One chip per file a room agent changed, set under its reply like the reply text. */
export function RoomAgentChangesView({ changes }: { changes: RoomAgentChanges }) {
  return (
    <div
      data-testid="room-agent-changes"
      role="group"
      aria-label={changes.agentName ? `Files changed by ${changes.agentName}` : "Files changed"}
      className="flex min-w-0 flex-col items-start gap-1.5 ps-9 sm:ps-11"
    >
      {changes.files.map((file) => (
        <FileChip key={file.path} file={file} />
      ))}
    </div>
  );
}

function FileChip({ file }: { file: RoomAgentFileChange }) {
  const [open, setOpen] = useState(false);
  const added = addedPatchLines(file.patch);
  const expandable = added !== "" || file.truncated;
  return (
    <div className="min-w-0 max-w-full">
      <button
        type="button"
        data-testid="room-agent-file"
        aria-expanded={expandable ? open : undefined}
        disabled={!expandable}
        onClick={() => setOpen((value) => !value)}
        className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-border bg-background px-2 py-1 text-sm text-foreground hover:bg-muted disabled:hover:bg-background"
      >
        <FileTextIcon
          className="size-3.5 shrink-0 text-slate-500 dark:text-slate-400"
          aria-hidden
        />
        <span className="min-w-0 truncate font-mono">{file.path}</span>
        <span className={cn("shrink-0", DIFF_TONE_CLASS.added)}>+{file.added}</span>
        {file.removed > 0 && (
          <span className={cn("shrink-0", DIFF_TONE_CLASS.removed)}>−{file.removed}</span>
        )}
        {expandable && (
          <ChevronDownIcon
            aria-hidden
            className={cn("size-3.5 shrink-0 text-muted-foreground", open && "rotate-180")}
          />
        )}
      </button>
      {open && (
        <div className="mt-1 max-w-full overflow-hidden rounded-md bg-zinc-950 text-zinc-100">
          {added && (
            <pre
              data-testid="room-agent-patch"
              className="max-h-80 overflow-auto p-3 font-mono text-xs leading-5"
            >
              {added}
            </pre>
          )}
          {file.truncated && (
            <p className="px-3 pb-2 pt-1 text-xs text-zinc-400">
              The change is longer than shown here.
            </p>
          )}
        </div>
      )}
    </div>
  );
}
