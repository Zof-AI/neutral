import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LandingFooter } from "./LandingFooter";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("LandingFooter", () => {
  it("credits Zof AI", () => {
    render(<LandingFooter />);
    expect(screen.getByText("Built by Zof AI")).toBeInTheDocument();
    expect(screen.queryByText(/databricks/i)).not.toBeInTheDocument();
  });

  it("links only to the Zof Neutral repo", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    render(<LandingFooter />);
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveTextContent(/GitHub$/);
    fireEvent.click(buttons[0]);
    expect(open).toHaveBeenCalledWith(
      "https://github.com/Zof-AI/zof-neutral",
      "_blank",
      "noopener",
    );
  });

  it("offers no app store or community links we do not run", () => {
    render(<LandingFooter />);
    for (const label of [/ios app/i, /android app/i, /discord/i]) {
      expect(screen.queryByRole("button", { name: label })).not.toBeInTheDocument();
    }
  });
});
