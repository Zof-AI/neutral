import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { GlobeIcon } from "lucide-react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Card, CardTile } from "./card";

afterEach(cleanup);

const icon = <GlobeIcon aria-hidden="true" />;

describe("Card", () => {
  it("is a borderless filled surface on the shared card radius", () => {
    render(<Card data-testid="card" />);
    const card = screen.getByTestId("card");
    expect(card.className).toContain("rounded-[var(--radius-card)]");
    expect(card.className).toContain("bg-(--card)");
    expect(card.className).not.toMatch(/\bring-1\b|shadow-card|\bborder\b/);
  });
});

describe("CardTile", () => {
  it("is one link holding the icon, pill, title and description", () => {
    render(
      <CardTile
        icon={icon}
        title="Website"
        description="Zof uses your site like a customer."
        pill="Open ↗"
        href="https://console.example.test/routines/new"
        target="_blank"
        rel="noopener noreferrer"
      />,
    );
    const link = screen.getByRole("link", { name: /Website/ });
    expect(link.getAttribute("href")).toBe("https://console.example.test/routines/new");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.textContent).toContain("Open ↗");
    expect(link.querySelectorAll("a, button, [tabindex]")).toHaveLength(0);
  });

  it("keeps the full description in the accessible name and tooltip despite the clamp", () => {
    const long =
      "A description long enough to wrap past the visual clamp on a narrow tile, which must still reach screen readers in full.";
    render(<CardTile icon={icon} title="Website" description={long} onClick={() => {}} />);
    const button = screen.getByRole("button", { name: new RegExp(long.replace(/[.,]/g, ".")) });
    expect(button).toBeTruthy();
    expect(screen.getByText(long).getAttribute("title")).toBe(long);
  });

  it("is one button when it runs an action", () => {
    const onClick = vi.fn();
    render(<CardTile icon={icon} title="Mobile app" pill="Try" onClick={onClick} />);
    const button = screen.getByRole("button", { name: /Mobile app/ });
    expect(button.getAttribute("type")).toBe("button");
    fireEvent.click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(button.querySelectorAll("a, button")).toHaveLength(0);
  });

  it("shows a badge beside the pill, inside the one link", () => {
    render(
      <CardTile
        icon={icon}
        title="Website"
        badge="Ready"
        pill="Open ↗"
        href="https://console.example.test/routines/new"
      />,
    );
    const link = screen.getByRole("link", { name: /Website/ });
    const badge = screen.getByText("Ready");
    expect(badge.getAttribute("data-slot")).toBe("card-badge");
    expect(badge.nextElementSibling?.textContent).toBe("Open ↗");
    expect(link.contains(badge)).toBe(true);
    expect(link.querySelectorAll("a, button, [tabindex]")).toHaveLength(0);
  });

  it("is static and unfocusable with no action", () => {
    render(<CardTile icon={icon} title="Code checks" data-testid="tile" />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByTestId("tile").tagName).toBe("DIV");
  });

  it("uses a title 1px over body text and a body-size description clamped to three lines", () => {
    render(<CardTile icon={icon} title="Desktop app" description="Install your app." />);
    expect(screen.getByText("Desktop app").className).toContain("text-[calc(var(--text-ui)+1px)]");
    const description = screen.getByText("Install your app.");
    expect(description.className).toContain("line-clamp-3");
    expect(description.className).toContain("text-ui");
    expect(description.className).toContain("text-muted-foreground");
  });

  it("shows hover and keyboard focus states only when interactive", () => {
    render(
      <>
        <CardTile icon={icon} title="A" onClick={() => {}} data-testid="active" />
        <CardTile icon={icon} title="B" data-testid="static" />
      </>,
    );
    expect(screen.getByTestId("active").className).toMatch(/hover:bg-muted/);
    expect(screen.getByTestId("active").className).toMatch(/focus-visible:ring-2/);
    expect(screen.getByTestId("static").className).not.toMatch(/hover:/);
  });
});
