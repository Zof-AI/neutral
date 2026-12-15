import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { SettingsGroup } from "./SettingsGroup";
import { SETTINGS_ROW_PADDING, SettingsRow } from "./SettingsRow";

afterEach(cleanup);

describe("SettingsRow", () => {
  it("puts the label and description left and the control right", () => {
    render(
      <SettingsRow
        label="Density"
        description="How much space the interface uses."
        labelId="density-label"
        control={<button type="button">Compact</button>}
        data-testid="row"
      />,
    );
    const row = screen.getByTestId("row");
    expect(row.dataset.slot).toBe("settings-row");
    expect(row.className).toContain("justify-between");
    expect(row.className).toContain(SETTINGS_ROW_PADDING);
    expect(row.firstElementChild?.textContent).toContain("Density");
    expect(row.lastElementChild?.textContent).toBe("Compact");
    expect(document.getElementById("density-label")?.textContent).toBe("Density");
  });

  it("pads rows from the density tokens, about 10px tall at Comfortable", () => {
    expect(SETTINGS_ROW_PADDING).toBe("px-(--density-row-x) py-(--density-row-y)");
  });

  it("can wrap a custom layout and keep the row geometry", () => {
    render(
      <SettingsRow data-testid="row">
        <span>Custom</span>
      </SettingsRow>,
    );
    expect(screen.getByTestId("row").className).toContain(SETTINGS_ROW_PADDING);
    expect(screen.getByTestId("row").className).not.toContain("justify-between");
  });
});

describe("SettingsGroup", () => {
  it("uses a quiet 12px muted heading", () => {
    render(
      <SettingsGroup title="Composer">
        <div />
      </SettingsGroup>,
    );
    const heading = screen.getByRole("heading", { name: "Composer" });
    expect(heading.className).toContain("text-meta");
    expect(heading.className).toContain("text-muted-foreground");
  });

  it("divides rows with a hairline instead of padding a boxed card", () => {
    render(
      <SettingsGroup title="Composer" testId="group">
        <div>One</div>
        <div>Two</div>
      </SettingsGroup>,
    );
    const card = screen
      .getByTestId("group")
      .querySelector<HTMLElement>("[data-slot=settings-group-card]")!;
    expect(card.className).toContain("[&>:not(:empty)~:not(:empty)]:border-t");
    expect(card.className).not.toContain("divide-y");
    expect(card.className).not.toMatch(/(^|\s)p-4(\s|$)/);
    expect(card.className).not.toMatch(/(^|\s)border(\s|$)/);
    // Rows that are not already SettingsRows get the same geometry.
    expect(card.className).toContain("[&>:not([data-slot=settings-row])]:py-(--density-row-y)");
  });

  it("puts hairlines only between non-empty rows, so a hidden empty last row adds none", () => {
    render(
      <SettingsGroup title="Desktop app" testId="group">
        <div>One</div>
        <div>Two</div>
        <div className="empty:hidden" />
      </SettingsGroup>,
    );
    const card = screen
      .getByTestId("group")
      .querySelector<HTMLElement>("[data-slot=settings-group-card]")!;
    const lined = [...card.querySelectorAll(":scope > :not(:empty) ~ :not(:empty)")];
    expect(lined.map((row) => row.textContent)).toEqual(["Two"]);
  });
});
