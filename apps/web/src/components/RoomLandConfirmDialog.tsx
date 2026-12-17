import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { RoomLandPreview } from "@/lib/roomMembers";

const filesText = (count: number) => `${count} ${count === 1 ? "file" : "files"}`;

function Counts({ files, added, removed }: { files: number; added: number; removed: number }) {
  return (
    <span className="shrink-0 text-muted-foreground tabular-nums">
      {filesText(files)} <span className="text-green-600 dark:text-green-400">+{added}</span>{" "}
      <span className="text-red-600 dark:text-red-400">−{removed}</span>
    </span>
  );
}

/** The owner's OK for work that lands without Zof: what lands, and that Zof didn't check it. */
export function RoomLandConfirmDialog({
  preview,
  onLand,
  onCancel,
  onConnectZof,
}: {
  preview: RoomLandPreview | null;
  onLand: (preview: RoomLandPreview) => void;
  onCancel: () => void;
  onConnectZof: () => void;
}) {
  return (
    <Dialog
      open={preview !== null}
      onOpenChange={(next) => {
        if (!next) onCancel();
      }}
    >
      {preview && (
        <DialogContent
          className="sm:max-w-md"
          data-testid="room-land-confirm"
          data-room-land-confirm=""
        >
          <DialogHeader>
            <DialogTitle>Land this work?</DialogTitle>
            <DialogDescription>Not checked by Zof. Only conflicts were checked.</DialogDescription>
          </DialogHeader>
          <ul
            className="flex max-h-60 flex-col gap-2 overflow-y-auto text-ui"
            aria-label="What will land"
          >
            {preview.agents.map((agent) => (
              <li
                key={agent.key}
                className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5"
              >
                <span className="min-w-0 break-words">
                  {agent.name}
                  {agent.working && <span className="text-muted-foreground"> · still working</span>}
                </span>
                <Counts {...agent} />
              </li>
            ))}
            {preview.agents.length > 1 && (
              <li className="flex flex-wrap items-baseline justify-between gap-x-3 border-t border-border pt-2">
                <span>Total</span>
                <Counts {...preview} />
              </li>
            )}
          </ul>
          <DialogFooter className="border-t-0 bg-transparent sm:items-center">
            <Button
              type="button"
              variant="link"
              className="px-0 text-sm text-muted-foreground sm:mr-auto"
              onClick={onConnectZof}
            >
              Connect Zof for a full check
            </Button>
            <Button type="button" variant="ghost" onClick={onCancel}>
              Cancel
            </Button>
            <Button type="button" onClick={() => onLand(preview)}>
              Land
            </Button>
          </DialogFooter>
        </DialogContent>
      )}
    </Dialog>
  );
}
