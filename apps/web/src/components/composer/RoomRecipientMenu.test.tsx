import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { RoomAgent } from "@/lib/roomMembers";
import { ChatAgentActions, RoomRecipientLine, RoomRecipientMenu } from "./RoomRecipientMenu";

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

  it("offers Switch agent only to who may switch the room's own agent", () => {
    const onSwitch = vi.fn();
    open({ onSwitch });
    fireEvent.click(screen.getByRole("menuitem", { name: "Switch agent…" }));
    expect(onSwitch).toHaveBeenCalledOnce();
    cleanup();
    open();
    expect(screen.queryByRole("menuitem", { name: "Switch agent…" })).toBeNull();
  });

  it("offers Add agent only where the person can add one", () => {
    const { onAdd } = open();
    fireEvent.click(screen.getByRole("menuitem", { name: "Add agent…" }));
    expect(onAdd).toHaveBeenCalledOnce();
    cleanup();
    open({ onAdd: undefined });
    expect(screen.queryByRole("menuitem", { name: "Add agent…" })).toBeNull();
  });
});

describe("ChatAgentActions", () => {
  const show = (props: Parameters<typeof ChatAgentActions>[0]) =>
    render(
      <DropdownMenu open>
        <DropdownMenuTrigger>menu</DropdownMenuTrigger>
        <DropdownMenuContent>
          <ChatAgentActions {...props} />
        </DropdownMenuContent>
      </DropdownMenu>,
    );

  it("offers a plain chat's owner both Switch and Add to this chat", () => {
    const onAdd = vi.fn();
    const onSwitch = vi.fn();
    show({ onAdd, onSwitch });
    fireEvent.click(screen.getByRole("menuitem", { name: "Switch agent…" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Add an agent to this chat…" }));
    expect(onSwitch).toHaveBeenCalledOnce();
    expect(onAdd).toHaveBeenCalledOnce();
  });

  it("offers others only what they may do, and nothing when they may do neither", () => {
    show({ onAdd: vi.fn() });
    expect(screen.queryByRole("menuitem", { name: "Switch agent…" })).toBeNull();
    cleanup();
    const view = show({});
    expect(view.queryAllByRole("menuitem")).toEqual([]);
  });
});
