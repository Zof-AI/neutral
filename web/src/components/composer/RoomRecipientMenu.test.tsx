import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { RoomAgent } from "@/lib/roomMembers";
import { RoomRecipientLine, RoomRecipientMenu } from "./RoomRecipientMenu";

const agent = (key: string, name: string, extra: Partial<RoomAgent> = {}): RoomAgent => ({
  key,
  name,
  harness: "claude-native",
  status: "idle",
  isDefault: false,
  addedByName: "Leila Arden",
  removable: true,
  canHandOff: false,
  handedOff: false,
  ...extra,
});
const main = agent("codex", "Codex", { harness: "codex-native", isDefault: true });
const finisher = agent("menu", "Claude Code · Menu finisher", { status: "working" });
const done = agent("old", "Claude Code · Old", { handedOff: true });

function open(props: Partial<Parameters<typeof RoomRecipientMenu>[0]> = {}) {
  const onPick = vi.fn();
  const onAdd = vi.fn();
  render(
    <DropdownMenu open>
      <DropdownMenuTrigger>menu</DropdownMenuTrigger>
      <DropdownMenuContent>
        <RoomRecipientMenu
          agents={[main, finisher, done]}
          recipient={finisher}
          onPick={onPick}
          onAdd={onAdd}
          {...props}
        />
      </DropdownMenuContent>
    </DropdownMenu>,
  );
  return { onPick, onAdd };
}

afterEach(cleanup);

describe("RoomRecipientLine", () => {
  it("names a picked agent, and stays away for the room's own", () => {
    const view = render(<RoomRecipientLine recipient={finisher} lost={null} />);
    expect(view.container).toHaveTextContent("To Claude Code · Menu finisher");
    view.rerender(<RoomRecipientLine recipient={main} lost={null} />);
    expect(view.container).toHaveTextContent(/^$/);
    // Mounted before it has anything to say, so a screen reader announces it.
    expect(screen.getByRole("status")).toBeInTheDocument();
    view.rerender(<RoomRecipientLine recipient={null} lost={null} />);
    expect(view.container).toBeEmptyDOMElement();
    view.rerender(<RoomRecipientLine recipient={main} lost="Menu finisher is gone." />);
    expect(screen.getByRole("status")).toHaveTextContent("Menu finisher is gone.");
    view.rerender(<RoomRecipientLine recipient={finisher} lost={null} commandFor="Codex" />);
    expect(view.container).toHaveTextContent(/^Commands go to Codex\.$/);
  });
});

describe("RoomRecipientMenu", () => {
  it("lists each agent in full with its state, and checks who gets the next message", () => {
    open();
    const rows = screen.getAllByRole("menuitemradio");
    expect(rows.map((row) => row.textContent)).toEqual([
      "CodexIdle",
      "Claude Code · Menu finisherWorking",
      "Claude Code · OldHanded off",
    ]);
    expect(rows.map((row) => row.getAttribute("aria-checked"))).toEqual(["false", "true", "false"]);
  });

  it("picks an agent, but never one that handed off", () => {
    const { onPick } = open();
    fireEvent.click(screen.getByRole("menuitemradio", { name: /Codex/ }));
    expect(onPick).toHaveBeenCalledExactlyOnceWith(main);
    const old = screen.getByRole("menuitemradio", { name: /Old/ });
    expect(old).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(old);
    expect(onPick).toHaveBeenCalledTimes(1);
  });

  it("offers Add agent only where the person can add one", () => {
    const { onAdd } = open();
    fireEvent.click(screen.getByRole("menuitem", { name: "Add agent…" }));
    expect(onAdd).toHaveBeenCalledOnce();
    cleanup();
    open({ onAdd: undefined });
    expect(screen.queryByRole("menuitem", { name: "Add agent…" })).toBeNull();
  });

  it("offers no switch unless the menu is given kinds to switch to", () => {
    open();
    expect(screen.queryByRole("menuitem", { name: /Switch the room's agent/ })).toBeNull();
    cleanup();
    open({ switchTo: [], onSwitch: vi.fn() });
    expect(screen.queryByRole("menuitem", { name: /Switch the room's agent/ })).toBeNull();
  });

  it("lists each kind to switch to and hands the picked one over", () => {
    const onSwitch = vi.fn();
    const codexChoice = { harness: "codex-native", name: "Codex" };
    open({ switchTo: [codexChoice, { harness: "pi-native", name: "Pi" }], onSwitch });
    expect(
      screen
        .getAllByRole("menuitem", { name: /Switch the room's agent/ })
        .map((row) => row.textContent),
    ).toEqual(["Switch the room's agent to Codex…", "Switch the room's agent to Pi…"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Switch the room's agent to Codex…" }));
    expect(onSwitch).toHaveBeenCalledWith(codexChoice);
  });
});
