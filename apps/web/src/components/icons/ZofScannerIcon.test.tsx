/// <reference types="node" />
import { readFileSync } from "node:fs";
import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ZofScannerIcon } from "./ZofScannerIcon";

afterEach(cleanup);

it("draws the two-bar mark with a visor slit and a centred dot", () => {
  const { container } = render(<ZofScannerIcon />);
  expect(container.querySelector("svg")).toHaveAttribute("viewBox", "0 0 180 180");
  const bars = Array.from(container.querySelectorAll("polygon")).map((p) =>
    p.getAttribute("points"),
  );
  expect(bars).toEqual(["18,35 162,35 162,82 55,82", "18,97 125,97 162,145 18,145"]);
  const slit = container.querySelector("rect")!;
  expect(slit).toHaveClass("fill-background");
  expect(["x", "y", "width", "height"].map((a) => slit.getAttribute(a))).toEqual([
    "72",
    "53",
    "80",
    "10",
  ]);
  const dot = container.querySelector("circle.zof-scan-dot")!;
  expect([dot.getAttribute("cx"), dot.getAttribute("cy")]).toEqual(["112", "58"]);
});

it("stops the sweep under reduced motion", () => {
  const css = readFileSync("src/index.css", "utf8").replace(/\s+/g, " ");
  expect(css).toContain(
    '@media (prefers-reduced-motion: reduce) { [data-scanning="true"] .zof-scan-dot { animation: none; } }',
  );
});
