import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Zip, type ZipHandle } from "./Zip";

interface FakeAnimation {
  part: string | undefined;
  iterations: number;
  duration: number;
  state: "running" | "paused" | "cancelled" | "reversed";
}
let animations: FakeAnimation[];
let reducedMotion: boolean;
let onScreen: (visible: boolean) => void;

const running = () => animations.filter((animation) => animation.state === "running");
const partsMoving = () => new Set(running().map((animation) => animation.part));

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  localStorage.clear();
  animations = [];
  reducedMotion = false;
  vi.stubGlobal("matchMedia", () => ({ matches: reducedMotion }));
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: (entries: { isIntersecting: boolean }[]) => void) {
        onScreen = (visible) => callback([{ isIntersecting: visible }]);
      }
      observe() {}
      disconnect() {}
    },
  );
  Element.prototype.animate = function (this: HTMLElement, _frames, options) {
    const { iterations = 1, duration } = options as KeyframeAnimationOptions;
    const record: FakeAnimation = {
      part: this.dataset.zipPart,
      iterations,
      duration: Number(duration),
      state: "running",
    };
    animations.push(record);
    return {
      cancel: () => (record.state = "cancelled"),
      reverse: () => (record.state = "reversed"),
      pause: () => (record.state = "paused"),
      play: () => (record.state = "running"),
      get playState() {
        return record.state;
      },
    } as unknown as Animation;
  };
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  delete (Element.prototype as Partial<Element>).animate;
});

describe("Zip", () => {
  it("waves on the day's first new chat only", () => {
    const first = render(<Zip scene="new-chat" size={100} />);
    expect(partsMoving()).toContain("handRight");
    first.unmount();
    animations = [];
    render(<Zip scene="new-chat" size={100} />);
    expect(animations).toEqual([]);
  });

  it("plays actions asked for together at the same time, and the next one replaces them", () => {
    const zip = createRef<ZipHandle>();
    render(<Zip ref={zip} scene="failed" size={100} />);
    animations = [];
    zip.current!.play(["scan", "wave"]);
    expect([...partsMoving()]).toEqual(expect.arrayContaining(["beam", "eyes", "handRight"]));
    zip.current!.play(["wink"]);
    expect([...partsMoving()].sort()).toEqual(["eyeRight", "head"]);
  });

  it("holds a scene's action until the scene changes", () => {
    const view = render(<Zip scene="checking" size={100} />);
    act(() => vi.advanceTimersByTime(60_000));
    expect(partsMoving()).toContain("beam");
    view.rerender(<Zip scene="failed" size={100} />);
    expect(partsMoving()).not.toContain("beam");
  });

  it("stops while off screen and carries on when back", () => {
    const { container } = render(<Zip scene="checking" size={100} />);
    act(() => onScreen(false));
    expect(running()).toEqual([]);
    expect(container.firstChild).toHaveAttribute("data-paused");
    act(() => onScreen(true));
    expect(partsMoving()).toContain("beam");
  });

  it("keeps still under reduced motion, showing only a held pose", () => {
    reducedMotion = true;
    render(<Zip scene="asleep" size={100} />);
    expect(animations.length).toBeGreaterThan(0);
    expect(animations.every(({ duration, iterations }) => duration === 0 && iterations === 1)).toBe(
      true,
    );
    cleanup();
    animations = [];
    render(<Zip scene="passed" size={100} />);
    expect(animations).toEqual([]);
    expect(document.querySelector(".zip-spark")).toBeNull();
  });

  it("lets only the newest Zip on the page move", () => {
    const first = render(<Zip scene="empty" size={100} />);
    const second = render(<Zip scene="empty" size={100} />);
    expect(first.container.firstChild).toHaveAttribute("data-still");
    expect(second.container.firstChild).not.toHaveAttribute("data-still");
    second.unmount();
    expect(first.container.firstChild).not.toHaveAttribute("data-still");
  });

  it("stops a held scene while another Zip is on, then carries on without arriving again", () => {
    render(<Zip scene="checking" size={100} />);
    expect(partsMoving()).toContain("beam");
    const later = render(<Zip scene="failed" size={100} />);
    const loops = () => running().filter(({ iterations }) => iterations === Infinity);
    expect(loops()).toEqual([]);
    later.unmount();
    expect(loops().map(({ part }) => part)).toContain("beam");
    cleanup();

    animations = [];
    render(<Zip scene="passed" size={100} />);
    const other = render(<Zip scene="failed" size={100} />);
    animations = [];
    other.unmount();
    expect(animations).toEqual([]);
  });

  it("is decoration unless it is the only status or can be clicked", () => {
    const view = render(<Zip scene="asleep" size={100} />);
    expect(view.container.firstChild).toHaveAttribute("aria-hidden", "true");
    view.rerender(<Zip scene="asleep" size={100} label="Zof is offline" />);
    expect(screen.getByRole("img", { name: "Zof is offline" })).toBeInTheDocument();
    const onTap = vi.fn();
    view.rerender(<Zip scene="asleep" size={100} label="Say hello" onTap={onTap} />);
    fireEvent.click(screen.getByRole("button", { name: "Say hello" }));
    expect(onTap).toHaveBeenCalledOnce();
  });
});
