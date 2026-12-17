import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { isDictating, markDictating, markSystemDictating } from "./dictationActivity";

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

it("counts as dictating until every microphone has stopped", () => {
  const one = markDictating();
  const two = markDictating();
  one();
  expect(isDictating()).toBe(true);
  two();
  expect(isDictating()).toBe(false);
});

it("takes the next key as the end of the system's own dictation, or a minute", () => {
  markSystemDictating();
  expect(isDictating()).toBe(true);
  window.dispatchEvent(new KeyboardEvent("keydown"));
  expect(isDictating()).toBe(false);
  vi.advanceTimersByTime(60_000);
  expect(isDictating()).toBe(false);

  markSystemDictating();
  vi.advanceTimersByTime(60_000);
  expect(isDictating()).toBe(false);
});
