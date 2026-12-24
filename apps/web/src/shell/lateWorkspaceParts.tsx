// The side panel's largest parts, each loaded when first shown rather than with the app.
import { ArrowLeftIcon } from "lucide-react";
import { latePart, useIdlePreload } from "@/components/latePart";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export const FileViewer = latePart(() => import("./FileViewer").then((m) => m.FileViewer), {
  name: "the file viewer",
  // The viewer's own frame, so nothing moves when it arrives and phones can go back meanwhile.
  frame: (content, { path, mobileOverlay, onClose }) => (
    <div
      data-testid="file-viewer-loading"
      className={cn(
        "flex min-h-0 flex-1 flex-col overflow-hidden bg-card",
        mobileOverlay && "fixed inset-0 z-50 shadow-lg",
      )}
    >
      <div className="flex min-h-[53px] min-w-0 shrink-0 items-center gap-2 border-b border-border px-4 py-3">
        {mobileOverlay && (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Close file viewer"
            onClick={onClose}
          >
            <ArrowLeftIcon className="size-4" />
          </Button>
        )}
        <span className="min-w-0 truncate font-mono text-sm text-muted-foreground">{path}</span>
      </div>
      {content}
    </div>
  ),
});

export const PullRequestPanel = latePart(
  () => import("./PullRequestPanel").then((m) => m.PullRequestPanel),
  { name: "pull requests" },
);

/** Loads the file viewer ahead of the first file opened from a list on screen. */
export function usePreloadedFileViewer(listShown: boolean): void {
  useIdlePreload(FileViewer.preload, listShown);
}
