import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ZofMarkIcon } from "./ZofMarkIcon";

afterEach(cleanup);

describe("ZofMarkIcon", () => {
  it("draws the two-bar mark with eyes on the top bar", () => {
    const { container } = render(<ZofMarkIcon />);
    const svg = container.querySelector("svg");
    expect(svg).toHaveAttribute("viewBox", "0 0 180 180");
    const bars = Array.from(container.querySelectorAll("polygon")).map((p) =>
      p.getAttribute("points"),
    );
    expect(bars).toEqual(["18,35 162,35 162,82 55,82", "18,97 125,97 162,145 18,145"]);
    const whites = Array.from(container.querySelectorAll("g.zof-eyes > circle"));
    expect(whites.map((c) => [c.getAttribute("cx"), c.getAttribute("r")])).toEqual([
      ["96", "14"],
      ["134", "14"],
    ]);
    // Whites use the background token so the eyes read in light and dark themes.
    for (const white of whites) expect(white).toHaveClass("fill-background");
  });

  it("wraps each pupil in a zof-pupil group inside the blink group", () => {
    const { container } = render(<ZofMarkIcon />);
    // ZofEyes finds these by class; a rename would freeze the eyes silently.
    const pupils = container.querySelectorAll("g.zof-eyes > g.zof-pupil");
    expect(pupils).toHaveLength(2);
    for (const pupil of pupils) {
      expect(pupil.querySelector("circle")).toHaveAttribute("r", "7");
    }
  });

  it("is decorative by default and themed through currentColor", () => {
    const { container } = render(<ZofMarkIcon className="otto-working h-4" />);
    const svg = container.querySelector("svg");
    expect(svg).toHaveAttribute("aria-hidden", "true");
    expect(svg).toHaveClass("otto-working", "h-4", "text-foreground");
    for (const bar of container.querySelectorAll("polygon")) {
      expect(bar).toHaveAttribute("fill", "currentColor");
    }
  });

  it("lets callers give it image semantics", () => {
    const { getByRole } = render(<ZofMarkIcon role="img" aria-label="Zof" aria-hidden={false} />);
    expect(getByRole("img", { name: "Zof" })).toBeInTheDocument();
  });
});
