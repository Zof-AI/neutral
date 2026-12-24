import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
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

/**
 * The OK before Land: the one commit's message, and without Zof, what lands and that Zof
 * didn't check it.
 */
export function RoomLandConfirmDialog({
  preview,
  onLand,
  onCancel,
  onConnectZof,
}: {
  preview: RoomLandPreview | null;
  onLand: (preview: RoomLandPreview, message: string) => void;
  onCancel: () => void;
  onConnectZof?: () => void;
}) {
  return (
    <Dialog
      open={preview !== null}
      onOpenChange={(next) => {
        if (!next) onCancel();
      }}
    >
      {preview && (
        <LandContent
          preview={preview}
          onLand={onLand}
          onCancel={onCancel}
          onConnectZof={onConnectZof}
        />
      )}
    </Dialog>
  );
}

function LandContent({
  preview,
  onLand,
  onCancel,
  onConnectZof,
}: {
  preview: RoomLandPreview;
  onLand: (preview: RoomLandPreview, message: string) => void;
  onCancel: () => void;
  onConnectZof?: () => void;
}) {
  // Mounted per preview, so each Land starts from the server's default message.
  const [message, setMessage] = useState(preview.message);
  const messageId = useId();
  const leftOutId = useId();
  const unchecked = preview.confirm !== null;
  return (
    <DialogContent
      className="sm:max-w-md"
      data-testid="room-land-confirm"
      data-room-land-confirm=""
    >
      <DialogHeader>
        <DialogTitle>Land this work?</DialogTitle>
        <DialogDescription>
          {unchecked
            ? "Not checked by Zof. Only conflicts were checked."
            : "Zof checks the combined work first, then it lands as one commit."}
        </DialogDescription>
      </DialogHeader>
      {unchecked && (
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
      )}
      {preview.withheld.length > 0 && (
        <div className="flex flex-col gap-1 text-ui">
          <span id={leftOutId} className="text-sm font-medium">
            Left out (looks like secrets)
          </span>
          <ul
            aria-labelledby={leftOutId}
            className="flex max-h-32 flex-col gap-0.5 overflow-y-auto font-mono text-xs text-muted-foreground"
          >
            {preview.withheld.map((path) => (
              <li key={path} className="break-all">
                {path}
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="flex flex-col gap-1.5">
        <label htmlFor={messageId} className="text-sm font-medium">
          Commit message
        </label>
        <Textarea
          id={messageId}
          value={message}
          onChange={(event) => setMessage(event.target.value)}
          rows={4}
          maxLength={5000}
          className="max-h-48 font-mono text-xs"
        />
      </div>
      <DialogFooter className="border-t-0 bg-transparent sm:items-center">
        {unchecked && onConnectZof && (
          <Button
            type="button"
            variant="link"
            className="px-0 text-sm text-muted-foreground sm:mr-auto"
            onClick={onConnectZof}
          >
            Connect Zof for a full check
          </Button>
        )}
        <Button type="button" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
        <Button
          type="button"
          disabled={!message.trim()}
          onClick={() => onLand(preview, message.trim())}
        >
          Land
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}
