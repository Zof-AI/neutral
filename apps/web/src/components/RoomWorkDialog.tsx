import { lazy, Suspense } from "react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

const RoomWorkView = lazy(() =>
  import("@/shell/RoomWorkView").then((module) => ({ default: module.RoomWorkView })),
);

/** The room's changes and activity over the whole screen, where there's no workspace sidebar. */
export function RoomWorkDialog({
  room,
  open,
  onOpenChange,
}: {
  room: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex h-dvh max-h-dvh w-screen max-w-none flex-col gap-0 rounded-none p-0 sm:max-w-none">
        <DialogHeader className="shrink-0 border-b border-border px-4 py-3">
          <DialogTitle>Changes and activity</DialogTitle>
          <DialogDescription className="sr-only">
            What each agent changed, and what happened in this room
          </DialogDescription>
        </DialogHeader>
        <Suspense fallback={null}>{open && <RoomWorkView room={room} active />}</Suspense>
      </DialogContent>
    </Dialog>
  );
}
