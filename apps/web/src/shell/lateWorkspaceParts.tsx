// The side panel's largest parts, each loaded when first shown rather than with the app.
import { useEffect } from "react";
import { ArrowLeftIcon } from "lucide-react";
import { latePart } from "@/components/latePart";
import { Button } from "@/components/ui/button";
import { runInIdleSlices } from "@/lib/idleWork";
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

/**
 * Loads the file viewer while the browser is idle and a file list shows, so the first file
 * opens at once too; not for people whose browser asks sites to save data.
 */
export function usePreloadedFileViewer(listShown: boolean): void {
  useEffect(() => {
    const { connection } = navigator as Navigator & { connection?: { saveData?: boolean } };
    if (!listShown || connection?.saveData) return undefined;
    return runInIdleSlices(() => {
      void FileViewer.preload();
      return true;
    });
  }, [listShown]);
}
