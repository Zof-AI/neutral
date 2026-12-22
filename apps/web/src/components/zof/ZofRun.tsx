import { type FormEvent, useCallback, useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowUpRightIcon, CheckCircle2Icon, CircleAlertIcon, CircleHelpIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CARD_SURFACE } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { Spinner } from "@/components/ui/spinner";
import { useViewerId } from "@/hooks/useViewerId";
import type { ZofPlanState } from "@/lib/renderItems";
import { cn } from "@/lib/utils";
import {
  fetchZofRoutines,
  readZofRun,
  startZofRun,
  withChoice,
  type ZofRoutine,
  type ZofRoomRun,
  type ZofRunAnswer,
  type ZofRunKind,
  type ZofRunReadKind,
  type ZofRunRequest,
  type ZofRunResult,
} from "@/lib/zofRuns";
import { ZofLiveView } from "./ZofLiveView";

/** How often a watched run is read; the server's own wait is short, so this stays light. */
export const RESULT_POLL_MS = 10_000;

function ExternalLink({ href, children }: { href: string; children: string }) {
  return (
    <Button variant="outline" className="min-h-11 rounded-full px-4 text-sm" asChild>
      <a href={href} target="_blank" rel="noopener noreferrer">
        {children}
        <ArrowUpRightIcon aria-hidden="true" />
      </a>
    </Button>
  );
}

const RESULT_LOOK = {
  passed: { icon: CheckCircle2Icon, word: "Passed", tone: "text-success" },
  failed: { icon: CircleAlertIcon, word: "Failed", tone: "text-destructive" },
  helped: { icon: CircleAlertIcon, word: "Passed with help", tone: "text-warning" },
  unknown: { icon: CircleHelpIcon, word: "Result unclear", tone: "text-muted-foreground" },
} as const;

function resultLook(result: ZofRunResult): keyof typeof RESULT_LOOK {
  if (result.state === "passed" || result.state === "failed") return result.state;
  return result.helped ? "helped" : "unknown";
}

const resultWord = (result: ZofRunResult) =>
  result.statusWord ?? RESULT_LOOK[resultLook(result)].word;

const stepsPassed = ({ steps }: ZofRunResult) =>
  steps && `${steps.passed} of ${steps.total} steps passed`;

/** What a screen reader hears when a watched run finishes. */
function announcementOf(label: string, result: ZofRunResult): string {
  const facts = result.summary || (stepsPassed(result) ? `${stepsPassed(result)}.` : "");
  return `${label}: ${resultWord(result)}. ${facts}`.trim();
}

/** How a run ended: Zof's word for it, one sentence, steps passed, then the step that failed. */
function RunResultSummary({ result }: { result: ZofRunResult }) {
  const look = resultLook(result);
  const { icon: Icon, tone } = RESULT_LOOK[look];
  const [failure, ...otherFailures] = result.failures;
  return (
    <div
      className="flex min-w-0 flex-col items-start gap-2 text-sm"
      data-testid="zof-run-result"
      data-tone={look}
    >
      <p className="flex items-center gap-2 text-base font-medium">
        <Icon aria-hidden="true" className={cn("size-5 shrink-0", tone)} />
        {resultWord(result)}
      </p>
      {result.summary && <p className="break-words">{result.summary}</p>}
      {result.steps && <p className="text-muted-foreground">{stepsPassed(result)}</p>}
      {failure && <p className="break-words text-muted-foreground">{failure}</p>}
      {(result.more || result.code || otherFailures.length > 0) && (
        <details className="w-full text-muted-foreground">
          <summary className="w-fit cursor-pointer py-1">Details</summary>
          <div className="flex flex-col gap-1 break-words pt-1">
            {result.more && <p>{result.more}</p>}
            {otherFailures.map((line) => (
              <p key={line}>{line}</p>
            ))}
            {result.code && <p>{`Failure code: ${result.code}`}</p>}
          </div>
        </details>
      )}
      {result.reportUrl && (
        <ExternalLink href={result.reportUrl}>Open the report in Zof</ExternalLink>
      )}
    </div>
  );
}

/** A started run: its live screen while it goes (routine and desktop runs), then its result. */
export function ZofRunWatch({
  runId,
  runKind,
  label,
  sessionId = null,
  posted = null,
  pollMs = RESULT_POLL_MS,
}: {
  runId: string;
  runKind: ZofRunReadKind;
  label: string | null;
  sessionId?: string | null;
  /** The result the server posted in the room; it needs no read as this person. */
  posted?: ZofRunResult | null;
  pollMs?: number;
}) {
  const [read, setRead] = useState<ZofRunResult | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [liveEnded, setLiveEnded] = useState(false);
  const onLiveEnded = useCallback(() => setLiveEnded(true), []);
  const result = posted ?? read;
  const finished = result !== null && result.state !== "running";
  const title = label ?? "Zof test";
  // Set once, when a run being watched finishes; a result that was already there isn't news.
  const [announced, setAnnounced] = useState<string | null>(finished ? "" : null);
  useEffect(() => {
    if (finished) setAnnounced((said) => said ?? announcementOf(title, result));
  }, [finished, result, title]);

  useEffect(() => {
    if (finished) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | null = null;
    const poll = async () => {
      const answer = await readZofRun(runId, runKind, sessionId, controller.signal);
      if (controller.signal.aborted) return;
      if (answer && "state" in answer) {
        setRead(answer);
        setNote(null);
        if (answer.state !== "running") return;
      } else if (answer && "outcome" in answer && answer.outcome !== "paused") {
        setNote(answer.message);
        return;
      }
      timer = setTimeout(() => void poll(), pollMs);
    };
    void poll();
    return () => {
      controller.abort();
      if (timer) clearTimeout(timer);
    };
    // `liveEnded` restarts the poll: the result is usually ready as soon as the screen is gone.
  }, [runId, runKind, sessionId, pollMs, finished, liveEnded]);

  return (
    <div className="flex flex-col gap-3" data-testid="zof-run-watch">
      <p className="text-sm font-medium">{title}</p>
      <p role="status" className="sr-only" data-testid="zof-run-announcement">
        {announced}
      </p>
      {!finished && !liveEnded && runKind === "routine" && (
        <ZofLiveView
          runId={runId}
          sessionId={sessionId}
          title="Watching live"
          onEnded={onLiveEnded}
        />
      )}
      {!finished && runKind === "mobile" && (
        <p className="text-sm text-muted-foreground">
          Running on a phone. The result is posted here.
        </p>
      )}
      {!finished && (
        <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
          <Spinner aria-hidden="true" />{" "}
          {note ?? (liveEnded ? "The run has ended. Getting the result…" : "Running…")}
        </p>
      )}
      {finished && result && <RunResultSummary result={result} />}
    </div>
  );
}

function PlanWaiting() {
  return <p className="text-sm">A plan is waiting for the person who asked to confirm it.</p>;
}

/** The plan a start would approve, with Start and Cancel. */
function PlanToConfirm({
  answer,
  busy,
  onStart,
  onCancel,
}: {
  answer: ZofRunAnswer;
  busy: boolean;
  onStart: () => void;
  onCancel: () => void;
}) {
  return (
    <>
      <dl className="flex flex-col gap-2 text-sm">
        {answer.plan.map((fact, index) => (
          <div key={`${index}:${fact.label}`} className="min-w-0">
            <dt className="text-xs text-muted-foreground">{fact.label}</dt>
            <dd className="break-words">{fact.value}</dd>
          </div>
        ))}
      </dl>
      {answer.planShortened && (
        <p className="text-sm text-muted-foreground">
          Shortened here. Read the full plan in Zof first.
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button className="min-h-11 rounded-full px-4" disabled={busy} onClick={onStart}>
          {busy ? "Starting…" : "Start"}
        </Button>
        <Button
          variant="outline"
          className="min-h-11 rounded-full px-4"
          disabled={busy}
          onClick={onCancel}
        >
          Cancel
        </Button>
        {answer.planUrl && (
          <ExternalLink href={answer.planUrl}>
            {answer.planShortened ? "Open the full plan" : "Open in Zof"}
          </ExternalLink>
        )}
      </div>
    </>
  );
}

/**
 * What Zof said to a start: the live run, a pick when the words matched more than one, the link
 * to approve a paid run in Zof, or why it couldn't start. Only `canAct` may pick or approve.
 */
export function ZofRunAnswerView({
  answer: first,
  request,
  sessionId = null,
  canAct,
  onCancel,
}: {
  answer: ZofRunAnswer;
  request: ZofRunRequest | null;
  sessionId?: string | null;
  canAct: boolean;
  /** Where Cancel goes back to; without it the card just says nothing started. */
  onCancel?: () => void;
}) {
  const [answer, setAnswer] = useState(first);
  const [current, setCurrent] = useState(request);
  const [busy, setBusy] = useState(false);
  const [cancelled, setCancelled] = useState(false);

  const retry = async (next: ZofRunRequest) => {
    setBusy(true);
    setCurrent(next);
    setAnswer(await startZofRun(next, sessionId));
    setBusy(false);
  };

  // In a room the server posts the run's own card, so this one only says it started.
  if (answer.outcome === "started" && sessionId !== null)
    return <p className="text-sm">{answer.message}</p>;
  if (answer.outcome === "started" && answer.runId && answer.runKind)
    return <ZofRunWatch runId={answer.runId} runKind={answer.runKind} label={answer.label} />;
  if (cancelled)
    return <p className="text-sm text-muted-foreground">Cancelled. Nothing started.</p>;
  // The plan is only its asker's to see; members of a room may have no Zof access.
  if (answer.outcome === "needs_confirmation" && !canAct) return <PlanWaiting />;
  const approve = answer.missing.find((m) => m.code === "needs_approval")?.fixUrl ?? null;
  return (
    <div className="flex flex-col gap-3" data-testid={`zof-run-${answer.outcome}`}>
      {answer.outcome === "needs_confirmation" && (
        <p className="text-sm font-medium">{answer.label ?? "Zof test"}</p>
      )}
      <p role="status" className="text-sm">
        {answer.message}
      </p>
      {answer.outcome === "needs_confirmation" && current && (
        <PlanToConfirm
          answer={answer}
          busy={busy}
          onStart={() =>
            void retry({
              ...current,
              show_only: undefined,
              confirmation: answer.confirmation ?? undefined,
            })
          }
          onCancel={onCancel ?? (() => setCancelled(true))}
        />
      )}
      {answer.outcome === "needs_choice" && canAct && current && answer.choiceField && (
        <div className="flex flex-wrap gap-2">
          {answer.choices.map((choice) => (
            <Button
              key={choice.value}
              variant="outline"
              className="min-h-11 rounded-full px-4 text-sm"
              disabled={busy}
              title={choice.description ?? undefined}
              onClick={() => void retry(withChoice(current, answer.choiceField!, choice.value))}
            >
              {choice.label}
            </Button>
          ))}
        </div>
      )}
      {answer.outcome === "needs_approval" && canAct && approve && (
        <ExternalLink href={approve}>Approve in Zof</ExternalLink>
      )}
      {answer.outcome !== "needs_approval" &&
        answer.missing.map(
          (m) =>
            m.fixUrl && (
              <ExternalLink key={`${m.code}:${m.fixUrl}`} href={m.fixUrl}>
                {m.detail}
              </ExternalLink>
            ),
        )}
      {answer.outcome === "paused" && canAct && current && (
        <Button
          variant="outline"
          className="min-h-11 self-start rounded-full px-4 text-sm"
          disabled={busy}
          onClick={() => void retry(current)}
        >
          Try again
        </Button>
      )}
    </div>
  );
}

const PROMPTS: Record<
  ZofRunKind,
  { field: "name" | "app" | "build"; label: string; hint: string }
> = {
  routine: { field: "name", label: "Routine name", hint: "e.g. Checkout" },
  desktop: { field: "app", label: "Desktop app", hint: "Which app; leave empty to choose" },
  mobile: { field: "build", label: "Android build", hint: "Which build; leave empty to choose" },
};

const ENVIRONMENTS: Record<string, string> = { prod: "Production", staging: "Staging" };

function routineFacts(routine: ZofRoutine): string {
  return [
    routine.site,
    routine.environment && ENVIRONMENTS[routine.environment],
    routine.lastResult ? `Last run: ${routine.lastResult}` : "Not run yet",
    !routine.canRun && "No saved steps yet",
    routine.paused && "Schedule paused",
  ]
    .filter(Boolean)
    .join(" · ");
}

/** The website routines to pick from; one Zof doesn't label stays, and the server checks it. */
function RoutinePicker({
  routines,
  picked,
  onPick,
}: {
  routines: ZofRoutine[];
  picked: string;
  onPick: (id: string) => void;
}) {
  return (
    <RadioGroup
      aria-label="Routine"
      value={picked}
      onValueChange={onPick}
      className="max-h-[min(18rem,40dvh)] gap-1 overflow-y-auto"
    >
      {routines.map((routine) => (
        <label
          key={routine.id}
          className="flex min-h-11 cursor-pointer items-start gap-3 rounded-md px-3 py-2 text-sm hover:bg-muted has-data-[state=checked]:bg-muted"
        >
          <RadioGroupItem value={routine.id} className="mt-0.5" />
          <span className="flex min-w-0 flex-col break-words">
            <span className="font-medium">{routine.name}</span>
            <span className="text-xs text-muted-foreground">{routineFacts(routine)}</span>
          </span>
        </label>
      ))}
    </RadioGroup>
  );
}

/** A Tests card's Run: say which one, start it as yourself, then watch it here. */
export function ZofRunLauncher({ kind }: { kind: ZofRunKind }) {
  const [words, setWords] = useState("");
  const [picked, setPicked] = useState("");
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState<{ answer: ZofRunAnswer; request: ZofRunRequest } | null>(null);
  const prompt = PROMPTS[kind];
  const { data: list, isPending } = useQuery({
    queryKey: ["zof-routines"],
    queryFn: ({ signal }) => fetchZofRoutines(signal),
    enabled: kind === "routine",
    gcTime: 0,
    retry: false,
  });
  // One with only a plan can start too, so it stays, after those with saved steps.
  const routines = (list?.routines ?? [])
    .filter((r) => r.target !== "desktop")
    .sort((a, b) => Number(b.canRun) - Number(a.canRun));

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const request: ZofRunRequest = kind === "routine" ? { kind, target: "web" } : { kind };
    if (words.trim()) request[prompt.field] = words.trim();
    else if (picked) request.routine_id = picked;
    if (kind === "mobile" && goal.trim()) request.goals = [goal.trim()];
    setBusy(true);
    setSent({ answer: await startZofRun(request), request });
    setBusy(false);
  };

  // A refusal leaves the form up, so the person can pick something else.
  if (sent && sent.answer.outcome !== "refused")
    return (
      <div className={cn(CARD_SURFACE, "flex flex-col gap-3 p-4")}>
        <ZofRunAnswerView
          answer={sent.answer}
          request={sent.request}
          canAct
          onCancel={() => setSent(null)}
        />
      </div>
    );
  if (kind === "routine" && isPending)
    return (
      <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Spinner aria-hidden="true" /> Getting your routines…
      </p>
    );
  if (list && !list.truncated && routines.length === 0)
    return (
      <p className="text-sm text-muted-foreground">No website routines yet. Create one in Zof.</p>
    );
  const typed = !list || list.truncated;
  return (
    <form className="flex flex-col gap-3" onSubmit={(event) => void submit(event)}>
      {routines.length > 0 && (
        <RoutinePicker
          routines={routines}
          picked={words.trim() ? "" : picked}
          onPick={(id) => {
            setPicked(id);
            setWords("");
          }}
        />
      )}
      {typed && (
        <label className="flex flex-col gap-1 text-sm">
          {routines.length > 0 ? "Not listed? Type its name" : prompt.label}
          <Input
            value={words}
            placeholder={prompt.hint}
            maxLength={200}
            onChange={(e) => setWords(e.target.value)}
          />
        </label>
      )}
      {kind === "mobile" && (
        <label className="flex flex-col gap-1 text-sm">
          What to check
          <Input
            value={goal}
            placeholder="e.g. Sign in and open the cart"
            maxLength={300}
            onChange={(e) => setGoal(e.target.value)}
          />
        </label>
      )}
      {sent && (
        <div role="alert">
          <ZofRunAnswerView
            key={sent.answer.message}
            answer={sent.answer}
            request={sent.request}
            canAct
          />
        </div>
      )}
      <Button
        type="submit"
        className="min-h-11 self-start rounded-full px-4"
        disabled={busy || (routines.length > 0 && !picked && !words.trim())}
      >
        {busy ? "Starting…" : "Run"}
      </Button>
      <p className="text-xs text-muted-foreground">
        Free runs start now. A paid run asks you to approve it in Zof.
      </p>
    </form>
  );
}

/** The asker's waiting plan, read from Zof as them because the room never holds it. */
function RoomPlan({
  request,
  roomId,
  state,
}: {
  request: ZofRunRequest;
  roomId: string;
  state: ZofPlanState;
}) {
  const [wanted, setWanted] = useState(false);
  const look: ZofRunRequest = { ...request, show_only: true };
  const { data, isFetching } = useQuery({
    queryKey: ["zof", "room-plan", roomId, request],
    queryFn: () => startZofRun(look, roomId),
    enabled: state === "newest" || wanted,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
  if (data) return <ZofRunAnswerView answer={data} request={look} sessionId={roomId} canAct />;
  if (isFetching)
    return (
      <p className="flex items-center gap-2 text-sm text-muted-foreground">
        <Spinner aria-hidden="true" /> Getting the plan…
      </p>
    );
  return (
    <Button
      variant="outline"
      className="min-h-11 self-start rounded-full px-4 text-sm"
      onClick={() => setWanted(true)}
    >
      Show the plan
    </Button>
  );
}

/** A room's Zof run item: the run being watched, the asker's card, or the posted result. */
export function ZofRoomRunCard({
  run,
  roomId,
  posted,
  plan = "older",
}: {
  run: ZofRoomRun;
  roomId: string;
  posted?: ZofRunResult;
  plan?: ZofPlanState;
}) {
  const viewerId = useViewerId();
  const isAsker = run.kind !== "result" && viewerId !== null && viewerId === run.askedBy;
  return (
    <div
      className={cn(CARD_SURFACE, "flex flex-col gap-3 p-4")}
      data-testid={`zof-room-${run.kind}`}
    >
      {run.kind === "run" && (
        <ZofRunWatch
          runId={run.runId}
          runKind={run.runKind}
          label={run.label}
          sessionId={roomId}
          posted={posted}
        />
      )}
      {run.kind === "result" && <RunResultSummary result={run.result} />}
      {run.kind === "plan" && plan === "started" && (
        <p className="text-sm">The plan was started.</p>
      )}
      {run.kind === "plan" &&
        plan !== "started" &&
        (isAsker && run.request ? (
          <RoomPlan request={run.request} roomId={roomId} state={plan} />
        ) : (
          <PlanWaiting />
        ))}
      {run.kind === "request" && (
        <ZofRunAnswerView
          answer={run.answer}
          request={run.request}
          sessionId={roomId}
          canAct={isAsker}
        />
      )}
    </div>
  );
}
