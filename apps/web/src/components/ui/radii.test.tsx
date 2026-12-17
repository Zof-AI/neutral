import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { Badge } from "./badge";
import { Command, CommandItem, CommandList } from "./command";
import { Dialog, DialogContent, DialogTitle } from "./dialog";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "./hover-card";
import { Popover, PopoverContent, PopoverTrigger } from "./popover";

// Zof Mono radii: overlays 12px, inputs 8px, menu rows 6px, badges 6px; nothing but pills rounder than 12px.
afterEach(cleanup);

describe("primitive radii follow the Zof Mono scale", () => {
  it("dialog is 12px", () => {
    render(
      <Dialog open onOpenChange={() => {}}>
        <DialogContent>
          <DialogTitle>Test</DialogTitle>
        </DialogContent>
      </Dialog>,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveClass("rounded-[12px]");
    expect(dialog).not.toHaveClass("rounded-[30px]");
  });

  it("popover and hover card are 12px", () => {
    render(
      <>
        <Popover open>
          <PopoverTrigger>p</PopoverTrigger>
          <PopoverContent data-testid="popover">body</PopoverContent>
        </Popover>
        <HoverCard open>
          <HoverCardTrigger>h</HoverCardTrigger>
          <HoverCardContent data-testid="hover">body</HoverCardContent>
        </HoverCard>
      </>,
    );
    expect(screen.getByTestId("popover")).toHaveClass("rounded-[12px]");
    expect(screen.getByTestId("hover")).toHaveClass("rounded-[12px]");
  });

  it("command surface is 12px and its rows are 6px", () => {
    render(
      <Command data-testid="command">
        <CommandList>
          <CommandItem data-testid="item">Row</CommandItem>
        </CommandList>
      </Command>,
    );
    expect(screen.getByTestId("command")).toHaveClass("rounded-[12px]!");
    const item = screen.getByTestId("item");
    expect(item).toHaveClass("rounded-md");
    expect(item.className).not.toMatch(/rounded-(sm|lg)/);
  });

  it("badge is 6px, not a pill", () => {
    render(<Badge data-testid="badge">New</Badge>);
    const badge = screen.getByTestId("badge");
    expect(badge).toHaveClass("rounded-md");
    expect(badge).not.toHaveClass("rounded-4xl");
  });
});
