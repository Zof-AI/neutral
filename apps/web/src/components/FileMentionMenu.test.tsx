import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ZOF_MENTION } from "@/lib/roomMembers";
import { FileMentionMenu } from "./FileMentionMenu";

afterEach(cleanup);

const props = {
  currentDir: "",
  activeIndex: -1,
  entries: [],
  loading: true,
  onOpenDir: vi.fn(),
  onAttach: vi.fn(),
};

describe("placement", () => {
  it("opens above the prompt by default and below its first line when placed below", () => {
    const { rerender } = render(<FileMentionMenu {...props} />);
    const wrapper = screen.getByTestId("file-mention-menu").parentElement;
    expect(wrapper?.className).toContain("bottom-full");

    rerender(<FileMentionMenu {...props} placement="below" />);
    const belowWrapper = screen.getByTestId("file-mention-menu").parentElement;
    expect(belowWrapper?.className).toContain("top-11");
    expect(belowWrapper?.className).not.toContain("bottom-full");
    // Capped to the window, the card shrinks to fit and its list is the only scroller.
    expect(belowWrapper?.className).toContain("max-h-[calc(100%-2.75rem)]");
    expect(belowWrapper?.className).not.toContain("overflow-y-auto");
  });
});

describe("room members", () => {
  const room = [
    { id: "zof", name: "Zof", kind: "zof" as const },
    { id: "agent:codex", name: "Codex", kind: "agent" as const, harness: "codex-native" },
    { id: "person:u2", name: "Theo Vale", kind: "person" as const, personId: "u2" },
  ];

  it("lists the room under its own heading before sessions, highlighting the active row", () => {
    const onPick = vi.fn();
    render(
      <FileMentionMenu
        {...props}
        loading={false}
        activeIndex={1}
        query="o"
        roomMembers={room}
        onPickRoomMember={onPick}
        sessionMenu={{
          rows: [],
          category: "sessions",
          level: null,
          openCategory: vi.fn(),
          goBack: vi.fn(),
        }}
      />,
    );
    const menu = screen.getByTestId("file-mention-menu");
    expect(menu.textContent).toMatch(/^In this roomZofCodexTVTheo ValeAttach a session's history/);
    expect(screen.getByTestId("room-mention-item-1")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("session-mention-category-sessions")).toHaveAttribute(
      "aria-selected",
      "false",
    );
    screen.getByTestId("room-mention-item-2").click();
    expect(onPick).toHaveBeenCalledWith(room[2]);
  });

  it("has no room heading when the room has nobody else to name", () => {
    render(<FileMentionMenu {...props} />);
    expect(screen.queryByText("In this room")).toBeNull();
  });

  it("shows Zof with its mark and what it does, named for screen readers", () => {
    const onPick = vi.fn();
    render(
      <FileMentionMenu
        {...props}
        loading={false}
        activeIndex={0}
        roomMembers={[ZOF_MENTION]}
        onPickRoomMember={onPick}
      />,
    );
    const row = screen.getByRole("option", { name: "Zof, Check this change" });
    expect(row).toHaveAttribute("aria-selected", "true");
    expect(row.querySelector('svg[data-mascot="zof"]')).not.toBeNull();
    expect(row).toHaveTextContent("ZofCheck this change");
    row.click();
    expect(onPick).toHaveBeenCalledWith(ZOF_MENTION);
  });
});
