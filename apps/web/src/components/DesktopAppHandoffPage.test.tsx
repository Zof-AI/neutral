import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DesktopAppHandoffPage } from "./DesktopAppHandoffPage";

afterEach(cleanup);

describe("DesktopAppHandoffPage", () => {
  it("shows Zip connecting, as decoration", () => {
    render(<DesktopAppHandoffPage conversationId="c1" />);
    const page = screen.getByTestId("desktop-app-handoff-page");
    const zip = page.querySelector("[data-zip-scene='connecting']");
    expect(zip).toHaveAttribute("aria-hidden", "true");
    expect(page.querySelector("svg[data-mascot='zof']")).toBeNull();
    expect(page.querySelector("img[src*='starfish']")).toBeNull();
  });
});
