import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { AnimatedZofNeutralPanel } from "./AnimatedZofNeutralPanel";

afterEach(cleanup);

describe("AnimatedZofNeutralPanel", () => {
  it("shows the Zof mascot when no operator logo is given", () => {
    render(<AnimatedZofNeutralPanel />);
    const region = screen.getByRole("region", { name: "Zof Neutral onboarding" });
    const mark = screen.getByRole("img", { name: "Zof" });
    expect(region).toContainElement(mark);
    expect(mark).toHaveClass("zof-neutral-panel-logo");
    expect(screen.queryByAltText("Zof Neutral")).toBeNull();
  });

  it("shows the operator logo instead of the mascot", () => {
    render(<AnimatedZofNeutralPanel branding={{ name: "Acme", logo: <span>acme logo</span> }} />);
    expect(screen.getByText("acme logo")).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "Zof" })).toBeNull();
  });
});
