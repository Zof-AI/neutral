import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DesktopAppHandoffPage } from "./DesktopAppHandoffPage";

afterEach(cleanup);

describe("DesktopAppHandoffPage", () => {
  it("shows the decorative Zof mark instead of Otto", () => {
    render(<DesktopAppHandoffPage conversationId="c1" />);
    const page = screen.getByTestId("desktop-app-handoff-page");
    const mark = page.querySelector("svg[data-mascot='zof']");
    expect(mark).toHaveAttribute("aria-hidden", "true");
    expect(page.querySelector("img")).toBeNull();
  });
});
