import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ZofEyes } from "./ZofEyes";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const nextFrame = () =>
  new Promise((resolve) => {
    requestAnimationFrame(() => resolve(undefined));
  });

function transformOf(pupil: SVGGElement): { tx: number; ty: number } | null {
  const match = pupil.style.transform.match(/^translate\((-?[\d.]+)px, (-?[\d.]+)px\)$/);
  if (!match) return null;
  return { tx: Number(match[1]), ty: Number(match[2]) };
}

function stubReducedMotion(reduce: boolean) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: reduce && query.includes("prefers-reduced-motion"),
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
}

function eyesGroup(container: HTMLElement): SVGGElement {
  const group = container.querySelector<SVGGElement>("g.zof-eyes");
  if (!group) throw new Error("ZofEyes did not render its eye group");
  return group;
}

describe("ZofEyes", () => {
  it("renders the Zof mark as an image named Zof", () => {
    render(<ZofEyes className="h-14" />);
    const svg = screen.getByRole("img", { name: "Zof" });
    expect(svg).toHaveAttribute("aria-hidden", "false");
    expect(svg).toHaveClass("h-14");
  });

  it("slides both pupils toward the pointer, at most 6 units", async () => {
    const { container } = render(<ZofEyes />);
    const svg = container.querySelector("svg");
    if (!svg) throw new Error("ZofEyes did not render an svg");
    // 180px box = 1px per viewBox unit, so the offset reads in viewBox units.
    vi.spyOn(svg, "getBoundingClientRect").mockReturnValue({
      left: 0,
      top: 0,
      right: 180,
      bottom: 180,
      width: 180,
      height: 180,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    } as DOMRect);
    const pupils = Array.from(container.querySelectorAll<SVGGElement>("g.zof-pupil"));
    expect(pupils).toHaveLength(2);

    await nextFrame();
    for (const pupil of pupils) expect(transformOf(pupil)).toBeNull();

    window.dispatchEvent(new MouseEvent("pointermove", { clientX: 1000, clientY: 58 }));
    await nextFrame();
    for (const pupil of pupils) {
      const t = transformOf(pupil);
      if (!t) throw new Error("pupil never received a transform");
      expect(t.tx).toBeCloseTo(6, 1);
      expect(Math.abs(t.ty)).toBeLessThan(0.1);
    }

    window.dispatchEvent(new MouseEvent("pointermove", { clientX: -1000, clientY: 58 }));
    await nextFrame();
    for (const pupil of pupils) expect(transformOf(pupil)?.tx).toBeCloseTo(-6, 1);
  });

  it("blinks about every four seconds", () => {
    stubReducedMotion(false);
    vi.useFakeTimers();
    const { container } = render(<ZofEyes />);
    const eyes = eyesGroup(container);
    expect(eyes.style.transform).not.toBe("scaleY(0.1)");

    act(() => vi.advanceTimersByTime(4000));
    expect(eyes.style.transform).toBe("scaleY(0.1)");

    act(() => vi.advanceTimersByTime(200));
    expect(eyes.style.transform).toBe("scaleY(1)");
  });

  it("stops blinking on unmount", () => {
    stubReducedMotion(false);
    vi.useFakeTimers();
    const { unmount } = render(<ZofEyes />);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("never blinks or tracks under reduced motion", async () => {
    stubReducedMotion(true);
    vi.useFakeTimers();
    const { container } = render(<ZofEyes />);
    const eyes = eyesGroup(container);

    act(() => vi.advanceTimersByTime(20_000));
    expect(eyes.style.transform).toBe("");

    vi.useRealTimers();
    window.dispatchEvent(new MouseEvent("pointermove", { clientX: 1000, clientY: 58 }));
    await nextFrame();
    for (const pupil of container.querySelectorAll<SVGGElement>("g.zof-pupil")) {
      expect(pupil.style.transform).toBe("");
    }
  });
});
