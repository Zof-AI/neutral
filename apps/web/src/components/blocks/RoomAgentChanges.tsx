import { lazy, Suspense, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { RoomAgentChanges } from "@/lib/conversationItems";
import { useTurnChangesOpener } from "@/shell/FileViewerContext";
import { EditedFilesCard } from "./EditedFilesCard";

const TurnDiffReview = lazy(() =>
  import("@/shell/TurnDiffReview").then((module) => ({ default: module.TurnDiffReview })),
);

/**
 * The files an agent's turn changed, under its reply. They open in the workspace's Changes
 * tab, or over the whole screen where there's no tabs sidebar, such as on a phone.
 */
export function RoomAgentChangesView({
  itemId,
  changes,
}: {
  itemId: string;
  changes: RoomAgentChanges;
}) {
  const openInSidebar = useTurnChangesOpener();
  const [dialog, setDialog] = useState<{ path?: string } | null>(null);
  return (
    <div data-testid="room-agent-changes" className="min-w-0">
      <EditedFilesCard
        files={changes.files}
        agentName={changes.agentName}
        withheld={changes.withheld}
        onView={(path) => {
          if (openInSidebar) openInSidebar(itemId, path);
          else setDialog({ path });
        }}
      />
      <Dialog open={dialog !== null} onOpenChange={(open) => !open && setDialog(null)}>
        <DialogContent className="flex h-dvh max-h-dvh w-screen max-w-none flex-col gap-0 rounded-none p-0 sm:max-w-none">
          <DialogHeader className="shrink-0 border-b border-border py-5 pr-14 pl-4">
            <DialogTitle>
              {changes.agentName ? `${changes.agentName}'s changes` : "Changes"}
            </DialogTitle>
            <DialogDescription className="sr-only">The files this turn changed</DialogDescription>
          </DialogHeader>
          <Suspense fallback={null}>
            {dialog && (
              <TurnDiffReview
                turnId={itemId}
                files={changes.files}
                revealPath={dialog.path}
                active
              />
            )}
          </Suspense>
        </DialogContent>
      </Dialog>
    </div>
  );
}
