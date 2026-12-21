import { useEffect, useId, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";
import { RoomAgentMark } from "@/components/RoomAgentMark";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import {
  AGENT_WORKING,
  BACKGROUND_WORK_RUNNING,
  briefSize,
  fetchHandoffBrief,
  fetchHandoffModels,
  HANDOFF_BRIEF_CAP,
  postHandoff,
  type RoomAgent,
  type RoomAgentChoice,
} from "@/lib/roomMembers";
import { ApiError } from "@/lib/sessionsApi";

function reason(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.message || fallback;
  return err instanceof Error && err.message ? err.message : fallback;
}

/**
 * The adder's review before a hand-off: which agent picks the work up and the brief
 * it starts from. Nothing happens until Start; the server's refusals show here.
 */
export function RoomHandoffDialog({
  open,
  onOpenChange,
  sessionId,
  agent,
  addable,
  onStarted,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sessionId: string;
  agent: RoomAgent;
  addable: readonly RoomAgentChoice[];
  onStarted?: () => void;
}) {
  const ids = useId();
  // Another kind first: handing off to the same kind is the rarer choice.
  const [harness, setHarness] = useState(() => {
    const ready = addable.filter((c) => !c.blocked);
    return (ready.find((c) => c.harness !== agent.harness) ?? ready[0])?.harness ?? "";
  });
  const [withDiff, setWithDiff] = useState(false);
  // Empty keeps the agent's default model; any other value is one the computer confirmed.
  const [model, setModel] = useState("");
  const [brief, setBrief] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The server refused because Start would end the agent's turn or a command it still runs.
  const [stopping, setStopping] = useState<"turn" | "background" | null>(null);
  const wouldStop = stopping !== null;
  const mainButton = useRef<HTMLButtonElement>(null);
  // Enter then means Wait, so nobody ends the command by accident.
  const [canStop, setCanStop] = useState(false);
  useEffect(() => {
    if (!wouldStop) return;
    mainButton.current?.focus();
    // On a phone it can appear where Start was: a second tap there must not press it.
    const timer = setTimeout(() => setCanStop(true), 700);
    return () => {
      clearTimeout(timer);
      setCanStop(false);
    };
  }, [wouldStop]);

  const draft = useQuery({
    queryKey: ["room-handoff", sessionId, agent.key, withDiff],
    queryFn: ({ signal }) => fetchHandoffBrief(sessionId, agent.key, withDiff, signal),
    enabled: open,
    // Never stale: a refetch on focus or reconnect would overwrite the person's edits.
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });
  const models = useQuery({
    queryKey: ["room-handoff-models", sessionId, agent.key, harness],
    queryFn: ({ signal }) => fetchHandoffModels(sessionId, agent.key, harness, signal),
    enabled: open && harness !== "",
    staleTime: 60_000,
    retry: false,
  });
  const modelChoices = models.data ?? [];
  // A model of the kind picked before is never sent with another kind.
  const pickedModel = modelChoices.some((choice) => choice.id === model) ? model : "";
  const draftBrief = draft.data?.brief;
  useEffect(() => {
    if (draftBrief !== undefined) setBrief(draftBrief);
  }, [draftBrief]);

  const edited = draftBrief !== undefined && brief !== draftBrief;

  const size = briefSize(brief);
  const ready = draft.isSuccess;
  const blocker = !ready
    ? null
    : size.over
      ? `Shorten the brief to ${HANDOFF_BRIEF_CAP.toLocaleString("en-US")} characters or fewer to start.`
      : brief.trim() === ""
        ? "Write a brief for the next agent."
        : null;
  const nextName = addable.find((c) => c.harness === harness)?.name ?? "The next agent";
  // The agent untagged messages reach is switched: the same hand-off, and they follow it.
  const switching = agent.takesUntagged ?? agent.isDefault;
  const shownError =
    error ?? (draft.isError ? reason(draft.error, "Couldn't build the brief. Try again.") : null);

  const startHandoff = async (stop: "turn" | "background" | null = null) => {
    setBusy(true);
    setError(null);
    setStopping(null);
    try {
      await postHandoff(sessionId, agent.key, {
        harness,
        ...(pickedModel && { model: pickedModel }),
        brief,
        withDiff,
        stopBackground: stop === "background",
        stopTurn: stop === "turn",
      });
      onStarted?.();
      onOpenChange(false);
    } catch (err) {
      const code = err instanceof ApiError ? err.code : null;
      setStopping(
        code === AGENT_WORKING ? "turn" : code === BACKGROUND_WORK_RUNNING ? "background" : null,
      );
      setError(reason(err, "Couldn't reach the server. Try again."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !busy && onOpenChange(next)}>
      <DialogContent
        // The body scrolls and the buttons stay in view, even on a short screen.
        className="flex max-h-[calc(100dvh-2rem)] flex-col sm:max-w-xl"
        data-testid="room-handoff-dialog"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <RoomAgentMark harness={agent.harness} className="size-5" />
            {switching ? `Switch ${agent.name} to another agent` : `Hand off ${agent.name}'s work`}
          </DialogTitle>
          <DialogDescription>
            {agent.isDefault
              ? `${nextName} picks up ${agent.name}'s files, unsaved ones included, on the same computer, and runs as you.`
              : `${nextName} picks up on the same branch and files, on the same computer, and runs as you.`}{" "}
            {switching
              ? `Untagged messages go to ${nextName} from now on; ${agent.name} stays listed but takes no more work.`
              : `${agent.name} stays listed but takes no more work.`}
          </DialogDescription>
        </DialogHeader>

        <div
          data-testid="room-handoff-body"
          className="-mx-1 grid min-h-0 flex-1 gap-4 overflow-y-auto px-1"
        >
          <div className="grid gap-1.5">
            <label htmlFor={`${ids}-agent`} className="text-sm font-medium">
              Next agent
            </label>
            <Select value={harness} onValueChange={setHarness} disabled={busy}>
              <SelectTrigger id={`${ids}-agent`} className="w-full text-sm">
                <SelectValue placeholder="Pick an agent" />
              </SelectTrigger>
              <SelectContent>
                {addable.map((choice) => (
                  <SelectItem
                    key={choice.harness}
                    value={choice.harness}
                    disabled={choice.blocked !== undefined}
                  >
                    <span className="flex items-center gap-2">
                      <RoomAgentMark harness={choice.harness} className="size-4" />
                      <span className="text-sm">{choice.name}</span>
                      {choice.blocked && (
                        <span className="text-sm text-muted-foreground">{choice.blocked}</span>
                      )}
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {addable.find((choice) => choice.harness === harness)?.note && (
              <p className="text-sm text-muted-foreground">
                {addable.find((choice) => choice.harness === harness)?.note}
              </p>
            )}
          </div>

          {modelChoices.length > 0 && (
            <div className="grid gap-1.5">
              <label htmlFor={`${ids}-model`} className="text-sm font-medium">
                Model
              </label>
              <Select
                value={pickedModel || "default"}
                onValueChange={(value) => setModel(value === "default" ? "" : value)}
                disabled={busy}
              >
                <SelectTrigger id={`${ids}-model`} aria-label="Model" className="w-full text-sm">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="default">Default model</SelectItem>
                  {modelChoices.map((choice) => (
                    <SelectItem key={choice.id} value={choice.id}>
                      {choice.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}
          {models.isError && (
            <p className="text-sm text-muted-foreground">
              Only the default model: {reason(models.error, "Couldn't list the models.")}
            </p>
          )}

          <div className="grid gap-1.5">
            <label htmlFor={`${ids}-brief`} className="text-sm font-medium">
              Brief for the next agent
            </label>
            {draft.isPending ? (
              <p className="flex items-center gap-2 text-sm text-muted-foreground">
                <Loader2Icon className="size-3.5 animate-spin" aria-hidden />
                Building the brief…
              </p>
            ) : (
              <Textarea
                id={`${ids}-brief`}
                value={brief}
                disabled={busy || !ready}
                onChange={(e) => setBrief(e.target.value)}
                className="min-h-32 max-h-[40dvh] font-mono text-xs max-md:max-h-[28dvh]"
              />
            )}
            <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
              <label className="flex cursor-pointer items-center gap-2 text-sm">
                <Checkbox
                  checked={withDiff}
                  // A new draft would replace the person's edits, so they reset them first.
                  disabled={busy || draft.isFetching || edited}
                  onCheckedChange={(checked) => setWithDiff(checked === true)}
                  aria-label="Include the full diff"
                />
                Include the full diff
              </label>
              {edited && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={busy}
                  onClick={() => setBrief(draftBrief)}
                >
                  Reset brief
                </Button>
              )}
              {ready && (
                <span
                  className={
                    size.over ? "text-sm text-destructive" : "text-sm text-muted-foreground"
                  }
                >
                  {size.line}
                </span>
              )}
            </div>
            {blocker && <p className="text-sm text-destructive">{blocker}</p>}
          </div>

          {shownError && (
            <p role="alert" className="text-sm text-destructive">
              {shownError}
              {draft.isError && (
                <Button
                  type="button"
                  variant="link"
                  size="sm"
                  disabled={draft.isFetching}
                  onClick={() => void draft.refetch()}
                >
                  Try again
                </Button>
              )}
            </p>
          )}
          {wouldStop && (
            // Away from where Cancel was, so an impatient click there never ends the command.
            <Button
              variant="outline"
              disabled={!canStop}
              onClick={() => void startHandoff(stopping)}
              className="mobile-touch-target justify-self-start"
            >
              {stopping === "turn" ? "Stop its turn and hand off" : "Stop it and hand off"}
            </Button>
          )}
        </div>

        <DialogFooter>
          {!wouldStop && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => onOpenChange(false)}
              className="mobile-touch-target"
            >
              Cancel
            </Button>
          )}
          <Button
            ref={mainButton}
            disabled={!wouldStop && (busy || !ready || blocker !== null || harness === "")}
            onClick={() => (wouldStop ? onOpenChange(false) : void startHandoff())}
            className="mobile-touch-target"
          >
            {busy && <Loader2Icon className="size-3.5 animate-spin" aria-hidden />}
            {wouldStop ? "Wait" : "Start"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
