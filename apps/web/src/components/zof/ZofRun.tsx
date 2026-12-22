import { type FormEvent, useEffect, useState } from "react";
import { ArrowUpRightIcon, CheckCircle2Icon, CircleAlertIcon, CircleHelpIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CARD_SURFACE } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { useViewerId } from "@/hooks/useViewerId";
import { cn } from "@/lib/utils";
import {
  readZofRun,
  startZofRun,
  withChoice,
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

function ResultLine({ result }: { result: ZofRunResult }) {
  const Icon =
    result.state === "passed" ? CheckCircle2Icon : result.state === "failed" ? CircleAlertIcon : CircleHelpIcon;
  const word = result.state === "passed" ? "Passed" : result.state === "failed" ? "Failed" : "Result unclear";
  return (
    <div className="flex flex-col gap-2" data-testid="zof-run-result">
      <p className="flex items-center gap-2 text-sm font-medium">
        <Icon aria-hidden="true" className={cn("size-4", result.state === "passed" && "text-success")} />
        {word}
        {result.summary && <span className="font-normal text-muted-foreground">· {result.summary}</span>}
      </p>
      {result.failures.length > 0 && (
        <ul className="list-disc pl-5 text-sm text-muted-foreground">
          {result.failures.map((failure) => (
            <li key={failure}>{failure}</li>
          ))}
        </ul>
      )}
      {result.reportUrl && <ExternalLink href={result.reportUrl}>Open the report in Zof</ExternalLink>}
    </div>
  );
}

/** A started run: its live screen while it goes (routine and desktop runs), then its result. */
export function ZofRunWatch({
  runId,
  runKind,
  label,
  sessionId = null,
  pollMs = RESULT_POLL_MS,
}: {
  runId: string;
  runKind: ZofRunReadKind;
  label: string | null;
  sessionId?: string | null;
  pollMs?: number;
}) {
  const [result, setResult] = useState<ZofRunResult | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const finished = result !== null && result.state !== "running";

  useEffect(() => {
    if (finished) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | null = null;
    const poll = async () => {
      const read = await readZofRun(runId, runKind, sessionId, controller.signal);
      if (controller.signal.aborted) return;
      if (read && "state" in read) {
        setResult(read);
        setNote(null);
        if (read.state !== "running") return;
      } else if (read && "outcome" in read && read.outcome !== "paused") {
        setNote(read.message);
        return;
      }
      timer = setTimeout(() => void poll(), pollMs);
    };
    void poll();
    return () => {
      controller.abort();
      if (timer) clearTimeout(timer);
    };
  }, [runId, runKind, sessionId, pollMs, finished]);

  return (
    <div className="flex flex-col gap-3" data-testid="zof-run-watch">
      <p className="text-sm font-medium">{label ?? "Zof test"}</p>
      {!finished && runKind === "routine" && (
        <ZofLiveView runId={runId} sessionId={sessionId} title="Watching live" />
      )}
      {!finished && runKind === "mobile" && (
        <p className="text-sm text-muted-foreground">Running on a phone. The result is posted here.</p>
      )}
      {!finished && (
        <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
          <Spinner aria-hidden="true" /> {note ?? "Running…"}
        </p>
      )}
      {finished && result && <ResultLine result={result} />}
    </div>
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
}: {
  answer: ZofRunAnswer;
  request: ZofRunRequest | null;
  sessionId?: string | null;
  canAct: boolean;
}) {
  const [answer, setAnswer] = useState(first);
  const [current, setCurrent] = useState(request);
  const [busy, setBusy] = useState(false);

  const retry = async (next: ZofRunRequest) => {
    setBusy(true);
    setCurrent(next);
    setAnswer(await startZofRun(next, sessionId));
    setBusy(false);
  };

  if (answer.outcome === "started" && answer.runId && answer.runKind)
    return (
      <ZofRunWatch runId={answer.runId} runKind={answer.runKind} label={answer.label} sessionId={sessionId} />
    );
  const approve = answer.missing.find((m) => m.code === "needs_approval")?.fixUrl ?? null;
  return (
    <div className="flex flex-col gap-3" data-testid={`zof-run-${answer.outcome}`}>
      <p className="text-sm">{answer.message}</p>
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

const PROMPTS: Record<ZofRunKind, { field: "name" | "app" | "build"; label: string; hint: string }> = {
  routine: { field: "name", label: "Routine", hint: "Which routine, e.g. Checkout" },
  desktop: { field: "app", label: "Desktop app", hint: "Which app, e.g. Ledger" },
  mobile: { field: "build", label: "Android build", hint: "Which build; leave empty to choose" },
};

/** A Tests card's Run: say which one, start it as yourself, then watch it here. */
export function ZofRunLauncher({ kind }: { kind: ZofRunKind }) {
  const [words, setWords] = useState("");
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState<{ answer: ZofRunAnswer; request: ZofRunRequest } | null>(null);
  const prompt = PROMPTS[kind];

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const request: ZofRunRequest = { kind };
    if (words.trim()) request[prompt.field] = words.trim();
    if (kind === "mobile" && goal.trim()) request.goals = [goal.trim()];
    setBusy(true);
    setSent({ answer: await startZofRun(request), request });
    setBusy(false);
  };

  if (sent)
    return (
      <div className={cn(CARD_SURFACE, "flex flex-col gap-3 p-4")}>
        <ZofRunAnswerView answer={sent.answer} request={sent.request} canAct />
      </div>
    );
  return (
    <form className="flex flex-col gap-3" onSubmit={(event) => void submit(event)}>
      <label className="flex flex-col gap-1 text-sm">
        {prompt.label}
        <Input value={words} placeholder={prompt.hint} maxLength={200} onChange={(e) => setWords(e.target.value)} />
      </label>
      {kind === "mobile" && (
        <label className="flex flex-col gap-1 text-sm">
          What to check
          <Input value={goal} placeholder="e.g. Sign in and open the cart" maxLength={300} onChange={(e) => setGoal(e.target.value)} />
        </label>
      )}
      <Button type="submit" className="min-h-11 self-start rounded-full px-4" disabled={busy}>
        {busy ? "Starting…" : "Run"}
      </Button>
      <p className="text-xs text-muted-foreground">Free runs start now. A paid run asks you to approve it in Zof.</p>
    </form>
  );
}

/** A room's Zof run item: the run being watched, the asker's card, or the posted result. */
export function ZofRoomRunCard({ run, roomId }: { run: ZofRoomRun; roomId: string }) {
  const viewerId = useViewerId();
  return (
    <div className={cn(CARD_SURFACE, "flex flex-col gap-3 p-4")} data-testid={`zof-room-${run.kind}`}>
      {run.kind === "run" && (
        <ZofRunWatch runId={run.runId} runKind={run.runKind} label={run.label} sessionId={roomId} />
      )}
      {run.kind === "result" && <ResultLine result={run.result} />}
      {run.kind === "request" && (
        <ZofRunAnswerView
          answer={run.answer}
          request={run.request}
          sessionId={roomId}
          canAct={viewerId !== null && viewerId === run.askedBy}
        />
      )}
    </div>
  );
}
