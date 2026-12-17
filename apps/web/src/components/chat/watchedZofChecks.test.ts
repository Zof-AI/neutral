import { cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ZofCheck } from "@/lib/zofVerification";
import { AWAITED_MS, useAwaitedResult, useWatchChecks } from "./watchedZofChecks";

const check = (run_id: string, status: ZofCheck["status"]): ZofCheck => ({
  source_item_id: "posted-id",
  repo: "demo/payments",
  commit: "a".repeat(40),
  run_id,
  status,
});
const watch = (run_id: string) => {
  const checks = [check(run_id, "running")];
  return renderHook(() => useWatchChecks(checks));
};
const isAwaited = (run_id: string) =>
  renderHook(() => useAwaitedResult(check(run_id, "passed"))).result.current;

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("counts a result as awaited while its check is watched, however long it runs", () => {
  watch("long");
  vi.advanceTimersByTime(AWAITED_MS * 100);
  expect(isAwaited("long")).toBe(true);
  expect(isAwaited("long")).toBe(false);
});

it("allows a moment between the running row leaving and the result arriving", () => {
  watch("moment").unmount();
  vi.advanceTimersByTime(AWAITED_MS - 1);
  expect(isAwaited("moment")).toBe(true);
});

it("forgets a check whose chat was left before it finished", () => {
  watch("left").unmount();
  vi.advanceTimersByTime(AWAITED_MS);
  expect(isAwaited("left")).toBe(false);
  expect(isAwaited("never seen")).toBe(false);
});
