import type { ZofCheck } from "./zofVerification";

// Any status outside the verifier's vocabulary reads as Inconclusive, so "hold" or "block" never shows.
export function resultWord(status: ZofCheck["status"]): "Passed" | "Failed" | "Inconclusive" {
  return status === "passed" ? "Passed" : status === "failed" ? "Failed" : "Inconclusive";
}

export type LedgerEntry = NonNullable<ZofCheck["ledger_entries"]>[number];

function validAmount(entry: LedgerEntry): boolean {
  return (
    typeof entry.amount_cents === "number" &&
    Number.isFinite(entry.amount_cents) &&
    typeof entry.currency === "string" &&
    entry.currency !== ""
  );
}

export function formatAmount(cents: number, currency: string): string {
  return `${currency} ${(cents / 100).toFixed(2)}`;
}

export function entryAmount(entry: LedgerEntry): string | null {
  return validAmount(entry) ? formatAmount(entry.amount_cents, entry.currency) : null;
}

export function shortCommit(commit: string | null | undefined): string | null {
  return typeof commit === "string" && commit ? commit.slice(0, 7) : null;
}

export function totalsByCurrency(check: ZofCheck): [string, number][] {
  const totals = new Map<string, number>();
  for (const entry of check.ledger_entries ?? []) {
    if (!validAmount(entry)) continue;
    totals.set(entry.currency, (totals.get(entry.currency) ?? 0) + entry.amount_cents);
  }
  return [...totals];
}

export type EvidenceKind =
  | "change"
  | "reason"
  | "order"
  | "charge"
  | "ledger_charges"
  | "duplicate_charges"
  | "total"
  | "run";

export interface EvidenceItem {
  kind: EvidenceKind;
  label: string;
  value: string;
  /** Set on charge and total rows with a valid amount, so speech need not parse `value`. */
  amount?: { cents: number; currency: string };
}

/** The card's facts in reading order, typed by kind so a charge id never passes for a label. */
export function evidenceItems(check: ZofCheck): EvidenceItem[] {
  const commit = shortCommit(check.commit);
  const items: EvidenceItem[] = [
    { kind: "change", label: "Change", value: commit ? `${check.repo} at ${commit}` : check.repo },
  ];
  if (check.reason) items.push({ kind: "reason", label: "Reason", value: check.reason });
  if (check.order_id) items.push({ kind: "order", label: "Order", value: check.order_id });
  for (const entry of check.ledger_entries ?? []) {
    const valid = validAmount(entry);
    items.push({
      kind: "charge",
      label: entry.charge_id,
      value: entryAmount(entry) ?? "Amount unavailable",
      ...(valid && { amount: { cents: entry.amount_cents, currency: entry.currency } }),
    });
  }
  if (check.ledger_charges != null && check.duplicate_charges != null) {
    items.push({
      kind: "ledger_charges",
      label: "Ledger charges",
      value: String(check.ledger_charges),
    });
    items.push({
      kind: "duplicate_charges",
      label: "Duplicate charges",
      value: String(check.duplicate_charges),
    });
  }
  for (const [currency, cents] of totalsByCurrency(check)) {
    items.push({
      kind: "total",
      label: "Total charged",
      value: formatAmount(cents, currency),
      amount: { cents, currency },
    });
  }
  items.push({ kind: "run", label: "Run", value: check.run_id });
  return items;
}

/** The card's facts as label/value pairs in reading order. */
export function evidenceRows(check: ZofCheck): { label: string; value: string }[] {
  return evidenceItems(check).map(({ label, value }) => ({ label, value }));
}
