import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { markDictating } from "@/lib/dictationActivity";
import { readMascotSound } from "@/lib/mascotSoundPreference";
import { FALLS_ASLEEP_MS, NewChatMascot } from "./NewChatMascot";

const scene = () => document.querySelector("[data-zip-scene]")?.getAttribute("data-zip-scene");

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("falls asleep when nobody is there and wakes when someone returns", () => {
  render(<NewChatMascot />);
  expect(scene()).toBe("new-chat");
  act(() => vi.advanceTimersByTime(FALLS_ASLEEP_MS - 1000));
  fireEvent.keyDown(window, { key: "a" });
  act(() => vi.advanceTimersByTime(FALLS_ASLEEP_MS - 1000));
  expect(scene()).toBe("new-chat");
  act(() => vi.advanceTimersByTime(1000));
  expect(scene()).toBe("asleep");
  act(() => vi.advanceTimersByTime(60_000));
  fireEvent.keyDown(window, { key: "a" });
  expect(scene()).toBe("back");
});

it("wakes once: dictating afterwards doesn't wake him again", () => {
  render(<NewChatMascot />);
  act(() => vi.advanceTimersByTime(FALLS_ASLEEP_MS));
  fireEvent.keyDown(window, { key: "a" });
  expect(scene()).toBe("back");
  act(() => vi.advanceTimersByTime(2000));
  expect(scene()).toBe("new-chat");
  let stop = () => {};
  act(() => {
    stop = markDictating();
  });
  act(() => stop());
  expect(scene()).toBe("new-chat");
});

it("listens while dictation is on", () => {
  render(<NewChatMascot />);
  let stop = () => {};
  act(() => {
    stop = markDictating();
  });
  expect(scene()).toBe("listening");
  act(() => stop());
  expect(scene()).toBe("new-chat");
});

it("has its sound one click away, and remembers the choice", () => {
  render(<NewChatMascot />);
  fireEvent.click(screen.getByRole("button", { name: "Turn sound off" }));
  expect(readMascotSound()).toBe(false);
  expect(screen.getByRole("button", { name: "Turn sound on" })).toBeInTheDocument();
});
