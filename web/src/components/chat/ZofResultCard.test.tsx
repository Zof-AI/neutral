import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ZofCheck } from "@/lib/zofVerification";
import { checkLabel, evidenceRows, resultTone, ZofResultCard } from "./ZofResultCard";

const base: ZofCheck = {
  source_item_id: "posted-id",
  repo: "demo/payments",
  commit: "abc1234" + "0".repeat(33),
  run_id: "run-1",
  status: "running",
};

const payment: ZofCheck = {
  ...base,
  status: "failed",
  reason: "The retry charged the card twice.",
  order_id: "order-1",
  ledger_entries: [
    { charge_id: "LED-001", amount_cents: 2500, currency: "USD" },
    { charge_id: "LED-002", amount_cents: 2500, currency: "USD" },
  ],
  ledger_charges: 2,
  duplicate_charges: 1,
};

const link = <button type="button">View verification receipt</button>;

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("shows one checking row with the short commit and elapsed time while running", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-11T10:00:12Z"));
  render(<ZofResultCard check={base} startedAt={Date.parse("2026-12-11T10:00:00Z")} />);
  const status = screen.getByRole("status");
  expect(status).toHaveTextContent("Checking commit abc1234…");
  expect(status).toHaveTextContent("12s");
  expect(screen.queryByRole("table")).toBeNull();
});

it("shows no elapsed time while running without a start time", () => {
  render(<ZofResultCard check={base} />);
  expect(screen.getByRole("status").textContent).toBe("Checking commit abc1234…");
});

it.each([
  ["passed", "Passed", "success"],
  ["failed", "Failed", "danger"],
  ["inconclusive", "Inconclusive", "neutral"],
] as const)("shows %s as one result word with its tone", (status, word, tone) => {
  render(<ZofResultCard check={{ ...base, status }} />);
  const words = ["Passed", "Failed", "Inconclusive", "Hold", "Block"].filter(
    (candidate) => screen.queryAllByText(new RegExp(`\\b${candidate}\\b`)).length > 0,
  );
  expect(words).toEqual([word]);
  expect(screen.getByText(word)).toHaveAttribute("data-tone", tone);
  expect(screen.getByRole("heading").textContent).toMatch(/^Zof · (?:Passed|Failed|Inconclusive)$/);
});

it("maps every status to a tone without a policy verdict", () => {
  expect(resultTone("passed")).toBe("success");
  expect(resultTone("failed")).toBe("danger");
  expect(resultTone("inconclusive")).toBe("neutral");
  expect(resultTone("running")).toBe("neutral");
});

it("never shows the Control Plane verdict as the result word", () => {
  render(
    <ZofResultCard
      check={{
        ...base,
        status: "passed",
        policy_verdict: { verdict: "block", source: "control_plane", decided_at: "now" },
      }}
    />,
  );
  expect(screen.getByRole("heading").textContent).toBe("Zof · Passed");
  expect(screen.queryByText(/hold|block/i)).toBeNull();
});

it("lays out a payment check's charges in a table with amounts aligned right", () => {
  render(<ZofResultCard check={payment} receiptLink={link} />);
  const table = screen.getByRole("table", { name: "Charge ledger" });
  const [body] = within(table).getAllByRole("rowgroup").slice(1, 2);
  const rows = within(body!).getAllByRole("row");
  expect(
    rows.map((row) =>
      within(row)
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ),
  ).toEqual([
    ["LED-001", "USD 25.00"],
    ["LED-002", "USD 25.00"],
  ]);
  expect(within(rows[0]!).getAllByRole("cell")[1]).toHaveClass("text-right");
  expect(within(table).getByText("USD 50.00")).toBeTruthy();
  expect(screen.getByText("Duplicate charges: 1")).toBeTruthy();
  expect(screen.getByText("order-1")).toBeTruthy();
});

it("renders a result with no ledger as reason, run and receipt link only", () => {
  render(
    <ZofResultCard
      check={{ ...base, status: "inconclusive", reason: "Evidence unavailable." }}
      receiptLink={link}
    />,
  );
  expect(screen.getByText("Evidence unavailable.")).toBeTruthy();
  expect(screen.getByText("run-1")).toBeTruthy();
  expect(screen.getByRole("button", { name: "View verification receipt" })).toBeTruthy();
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.queryByText(/Duplicate|Order|Total/)).toBeNull();
  expect(document.body.textContent).not.toMatch(/undefined|null|NaN/);
});

it("gives evidence rows in reading order", () => {
  expect(evidenceRows(payment)).toEqual([
    { label: "Change", value: "demo/payments at abc1234" },
    { label: "Reason", value: "The retry charged the card twice." },
    { label: "Order", value: "order-1" },
    { label: "LED-001", value: "USD 25.00" },
    { label: "LED-002", value: "USD 25.00" },
    { label: "Ledger charges", value: "2" },
    { label: "Duplicate charges", value: "1" },
    { label: "Total charged", value: "USD 50.00" },
    { label: "Run", value: "run-1" },
  ]);
});

it("gives only the recorded evidence rows when there is no ledger", () => {
  expect(evidenceRows({ ...base, status: "inconclusive" })).toEqual([
    { label: "Change", value: "demo/payments at abc1234" },
    { label: "Run", value: "run-1" },
  ]);
});

it.each(["hold", "block", "error", "pass", "", undefined, 7])(
  "reads an off-vocabulary status %j as Inconclusive without throwing",
  (status) => {
    const check = { ...base, status } as unknown as ZofCheck; // Malformed server data on purpose.
    render(<ZofResultCard check={check} />);
    expect(screen.getByRole("heading").textContent).toBe("Zof · Inconclusive");
    expect(screen.getByText("Inconclusive")).toHaveAttribute("data-tone", "neutral");
    expect(screen.queryByText(/hold|block|error|pass\b/i)).toBeNull();
    expect(checkLabel(check)).toBe("Zof · Inconclusive");
    expect(resultTone(check.status)).toBe("neutral");
  },
);

it("never prints undefined or NaN for a ledger entry missing its amount or currency", () => {
  const check = {
    ...payment,
    ledger_entries: [
      { charge_id: "LED-001", amount_cents: 2500, currency: "USD" },
      { charge_id: "LED-002", currency: "USD" },
      { charge_id: "LED-003", amount_cents: 2500 },
    ],
  } as unknown as ZofCheck; // Malformed server data on purpose.
  render(<ZofResultCard check={check} />);
  const table = screen.getByRole("table", { name: "Charge ledger" });
  expect(table.textContent).not.toMatch(/undefined|NaN/);
  expect(screen.getByText("LED-002").closest("tr")).toHaveTextContent("—");
  expect(
    within(table).getByRole("rowheader", { name: "Total charged" }).nextSibling,
  ).toHaveTextContent("USD 25.00");
  const rows = evidenceRows(check);
  expect(JSON.stringify(rows)).not.toMatch(/undefined|NaN/);
  expect(rows).toContainEqual({ label: "LED-002", value: "Amount unavailable" });
  expect(rows).toContainEqual({ label: "Total charged", value: "USD 25.00" });
});

it("omits the commit when the check has none", () => {
  const check = { ...base, status: "passed", commit: undefined } as unknown as ZofCheck;
  render(<ZofResultCard check={check} />);
  expect(document.body.textContent).not.toMatch(/undefined| at $/);
  expect(evidenceRows(check)[0]).toEqual({ label: "Change", value: "demo/payments" });
  cleanup();
  render(<ZofResultCard check={{ ...check, status: "running" }} />);
  expect(screen.getByRole("status").textContent).toBe("Checking the commit…");
});

it.each([
  ["passed", "passed"],
  ["failed", "not-passed"],
  ["inconclusive", "not-passed"],
] as const)("reacts to a check that finishes %s while you watch", (status, scene) => {
  const { container, rerender } = render(<ZofResultCard check={base} />);
  const mascot = () => container.querySelector("h3 [data-zip-scene]");
  expect(mascot()).toHaveAttribute("data-zip-scene", "checking");
  rerender(<ZofResultCard check={{ ...payment, status }} />);
  expect(mascot()).toHaveAttribute("data-zip-scene", scene);
});

it("shows only a still mark on a check from history", () => {
  const { container } = render(<ZofResultCard check={payment} />);
  const mark = container.querySelector('h3 svg[data-mascot="zip-head"]');
  expect(mark).not.toBeNull();
  expect(mark).not.toHaveAttribute("data-scanning");
  expect(container.querySelector("[data-zip-scene]")).toBeNull();
  expect(screen.queryByRole("button", { name: /turn sound/i })).toBeNull();
  expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent("Zof · Failed");
});

it("sits on the shared borderless card surface", () => {
  render(<ZofResultCard check={payment} />);
  const card = screen.getByRole("region", { name: "Zof verification result" });
  expect(card.className).toContain("rounded-[var(--radius-card)]");
  expect(card.className).not.toMatch(/\bborder\b/);
});
