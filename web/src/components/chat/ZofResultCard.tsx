import { useEffect, useState, type ReactNode } from "react";
import { Zip } from "@/components/zip/Zip";
import { ZipHead } from "@/components/zip/ZipHead";
import { ZipSoundButton } from "@/components/zip/ZipSoundButton";
import { CARD_SURFACE } from "@/components/ui/card";
import { cn } from "@/lib/utils";
import type { ZofCheck } from "@/lib/zofVerification";
import {
  entryAmount,
  formatAmount,
  resultWord,
  shortCommit,
  totalsByCurrency,
} from "@/lib/zofEvidence";

import { useAwaitedResult } from "./watchedZofChecks";

export { evidenceRows, formatAmount, resultWord } from "@/lib/zofEvidence";

type Tone = "success" | "danger" | "neutral";

const toneText: Record<Tone, string> = {
  success: "text-[var(--success)]",
  danger: "text-[var(--destructive)]",
  neutral: "text-muted-foreground",
};

// Only the verifier's status sets the tone; a Control Plane verdict never reaches this word.
export function resultTone(status: ZofCheck["status"]): Tone {
  return status === "passed" ? "success" : status === "failed" ? "danger" : "neutral";
}

export function checkLabel(check: ZofCheck): string {
  return check.status === "running" ? "Zof · Checking…" : "Zof · " + resultWord(check.status);
}

/** Order, charge table and counts; renders nothing when the receipt recorded none of them. */
export function EvidenceTable({ check }: { check: ZofCheck }) {
  const entries = check.ledger_entries ?? [];
  const totals = totalsByCurrency(check);
  const counts = check.ledger_charges != null && check.duplicate_charges != null;
  if (!check.order_id && !entries.length && !counts) return null;
  return (
    <div className="min-w-0 space-y-1">
      {check.order_id && (
        <p className="break-all">
          Order <code className="font-mono">{check.order_id}</code>
        </p>
      )}
      {!!entries.length && (
        <table aria-label="Charge ledger" className="w-full border-collapse text-left">
          <thead className="text-micro text-muted-foreground">
            <tr className="border-b border-border">
              <th scope="col" className="py-1 pr-3 font-normal">
                Charge
              </th>
              <th scope="col" className="py-1 text-right font-normal">
                Amount
              </th>
            </tr>
          </thead>
          <tbody>
            {entries.map((entry) => (
              <tr key={entry.charge_id} className="border-b border-border/60">
                <td className="break-all py-1 pr-3 font-mono">{entry.charge_id}</td>
                <td className="whitespace-nowrap py-1 text-right font-mono tabular-nums">
                  {entryAmount(entry) ?? "—"}
                </td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            {totals.map(([currency, cents]) => (
              <tr key={currency} className="font-medium">
                <th scope="row" className="py-1 pr-3 text-left font-medium">
                  Total charged
                </th>
                <td className="whitespace-nowrap py-1 text-right font-mono tabular-nums">
                  {formatAmount(cents, currency)}
                </td>
              </tr>
            ))}
          </tfoot>
        </table>
      )}
      {counts && (
        <p className="text-muted-foreground">
          <span>Ledger charges: {check.ledger_charges}</span> ·{" "}
          <span>Duplicate charges: {check.duplicate_charges}</span>
        </p>
      )}
    </div>
  );
}

function formatElapsed(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
}

function useElapsed(startedAt: number | undefined): string | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (startedAt === undefined) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [startedAt]);
  return startedAt === undefined ? null : formatElapsed(now - startedAt);
}

/** The live running row; elapsed time shows only when the caller knows when the check started. */
export function CheckingRow({ check, startedAt }: { check: ZofCheck; startedAt?: number }) {
  const elapsed = useElapsed(startedAt);
  const commit = shortCommit(check.commit);
  return (
    <div role="status" className="flex min-w-0 items-center gap-2">
      <span
        aria-hidden="true"
        className="size-1.5 shrink-0 rounded-full bg-muted-foreground motion-safe:animate-pulse"
      />
      <span className="min-w-0">
        {commit ? (
          <>
            Checking commit <code className="font-mono">{commit}</code>…
          </>
        ) : (
          "Checking the commit…"
        )}
      </span>
      {elapsed && (
        <span className="ml-auto shrink-0 font-mono text-micro tabular-nums text-muted-foreground">
          {elapsed}
        </span>
      )}
    </div>
  );
}

export function ZofResultCard({
  check,
  startedAt,
  receiptLink,
  headerAction,
}: {
  check: ZofCheck;
  startedAt?: number;
  receiptLink?: ReactNode;
  /** Sits beside the result word, such as Read aloud; passed in so this card does not import speech. */
  headerAction?: ReactNode;
}) {
  const running = check.status === "running";
  // An awaited result gets the character and its reaction; one from history, just the mark.
  const awaited = useAwaitedResult(check);
  const commit = shortCommit(check.commit);
  const tone = resultTone(check.status);
  return (
    <section
      aria-label="Zof verification result"
      className={cn(
        CARD_SURFACE,
        "min-w-0 max-w-[min(560px,100%)] space-y-2.5 px-(--density-card-x) py-(--density-card-y) text-sm",
      )}
    >
      <div className="flex min-w-0 items-center justify-between gap-2">
        <h3 className="flex min-w-0 items-center gap-2 text-[calc(var(--text-ui)+1px)] font-medium">
          {awaited ? (
            <Zip
              scene={running ? "checking" : check.status === "passed" ? "passed" : "not-passed"}
              size={56}
            />
          ) : (
            <ZipHead className="h-5 w-auto" />
          )}
          <span className="min-w-0">
            Zof
            {!running && (
              <>
                {" · "}
                <span data-tone={tone} className={toneText[tone]}>
                  {resultWord(check.status)}
                </span>
              </>
            )}
          </span>
        </h3>
        <div className="flex shrink-0 items-center gap-1">
          {awaited && <ZipSoundButton />}
          {headerAction}
        </div>
      </div>
      {running ? (
        <CheckingRow check={check} startedAt={startedAt} />
      ) : (
        <>
          {check.reason && <p>{check.reason}</p>}
          <p className="break-all text-muted-foreground">
            <code className="font-mono">{check.repo}</code>
            {commit && (
              <>
                {" at "}
                <code className="font-mono" title={check.commit}>
                  {commit}
                </code>
              </>
            )}
          </p>
          <EvidenceTable check={check} />
        </>
      )}
      <footer
        className={cn(
          "flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-meta",
          !running && "border-t border-border pt-2",
        )}
      >
        <span className="min-w-0 break-all text-muted-foreground">
          Run <code className="font-mono">{check.run_id}</code>
        </span>
        {receiptLink}
      </footer>
    </section>
  );
}
