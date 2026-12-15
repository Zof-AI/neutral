// A shared room's work: its unlanded changes by author, and its activity.

import { useState } from "react";
import { RoomActivityFeed } from "@/components/RoomActivityFeed";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { RoomChangesReview } from "./RoomChangesReview";

const PANEL = "flex min-h-0 flex-1 flex-col";

export function RoomWorkView({
  room,
  revealPath,
  active,
}: {
  room: string;
  revealPath?: string;
  active: boolean;
}) {
  const [view, setView] = useState("changes");
  return (
    <Tabs value={view} onValueChange={setView} className="min-h-0 flex-1 gap-0">
      <div className="shrink-0 border-b border-border px-3 py-1.5">
        <TabsList aria-label="Room work" className="max-md:h-11!">
          <TabsTrigger value="changes">Changes</TabsTrigger>
          <TabsTrigger value="activity">Activity</TabsTrigger>
        </TabsList>
      </div>
      {/* Kept mounted, so the reader's place in the diffs survives a look at the activity. */}
      <TabsContent value="changes" forceMount hidden={view !== "changes"} className={PANEL}>
        <RoomChangesReview
          room={room}
          revealPath={revealPath}
          active={active && view === "changes"}
        />
      </TabsContent>
      <TabsContent value="activity" className={PANEL}>
        <RoomActivityFeed room={room} active={active} />
      </TabsContent>
    </Tabs>
  );
}
