import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ThirdEyeInviteCard } from "./ThirdEyeInviteCard";

const { copyTextMock } = vi.hoisted(() => ({
  copyTextMock: vi.fn((_text: string) => Promise.resolve()),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  copyTextMock.mockClear();
});

function stubReducedMotion(reduce: boolean) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: reduce && query.includes("prefers-reduced-motion"),
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  );
}

const BODY =
  "Your agents built it. Zof runs the change and checks it really works, with the evidence to show for it. Zof isn’t connected in this room yet.";

function arm(container: HTMLElement): Element {
  const element = container.querySelector("[data-lens-arm]");
  if (!element) throw new Error("Lens rendered no arm");
  return element;
}

describe("ThirdEyeInviteCard", () => {
  it("sits on the shared borderless card surface", () => {
    render(<ThirdEyeInviteCard variant="connect" onNotNow={() => {}} />);
    const card = screen.getByRole("region", { name: "Zof" });
    expect(card.className).toContain("rounded-[var(--radius-card)]");
    expect(card.className).not.toMatch(/\bborder\b/);
  });

  it("says workspace instead of room outside a room, collapsed too", () => {
    const { rerender } = render(
      <ThirdEyeInviteCard variant="server" onNotNow={() => {}} context="workspace" />,
    );
    expect(screen.getByText(/Zof isn’t connected to this workspace yet\./)).toBeInTheDocument();
    expect(screen.queryByText(/in this room/)).toBeNull();
    rerender(
      <ThirdEyeInviteCard variant="server" collapsed onNotNow={() => {}} context="workspace" />,
    );
    expect(screen.getByText("Zof isn’t connected to this workspace yet.")).toBeInTheDocument();
  });

  it("introduces Zof with the Lens character, heading and body", () => {
    render(<ThirdEyeInviteCard variant="member" onNotNow={() => {}} />);
    expect(screen.getByRole("img", { name: "Zof" })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Add a third eye before you ship" }),
    ).toBeInTheDocument();
    expect(screen.getByText(BODY)).toBeInTheDocument();
  });

  it("sends whoever runs the server to the setup guide", () => {
    render(<ThirdEyeInviteCard variant="server" onNotNow={() => {}} />);
    expect(screen.getByRole("link", { name: "Set up Zof" })).toHaveAttribute(
      "href",
      expect.stringContaining("docs/zof-setup.md"),
    );
    expect(
      screen.getByText("For self-hosted Neutral: a two-step guide for whoever runs this server."),
    ).toBeInTheDocument();
  });

  it("sends an admin to the Zof connection settings", () => {
    render(<ThirdEyeInviteCard variant="connect" onNotNow={() => {}} />);
    expect(screen.getByRole("link", { name: "Connect Zof" })).toHaveAttribute(
      "href",
      "/settings/integrations?tab=accounts",
    );
    expect(
      screen.getByText("Takes a minute: you approve it in your Zof Console."),
    ).toBeInTheDocument();
  });

  it("copies a note with the settings link for an admin, then says Copied", async () => {
    render(<ThirdEyeInviteCard variant="member" onNotNow={() => {}} />);
    expect(
      screen.getByText("Copies a short note with a link your admin can open."),
    ).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Ask an admin to connect" }));
    });

    expect(copyTextMock).toHaveBeenCalledWith(
      expect.stringContaining(`${window.location.origin}/settings/integrations?tab=accounts`),
    );
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("shows the note to copy by hand when the clipboard refuses", async () => {
    copyTextMock.mockRejectedValueOnce(new Error("denied"));
    render(<ThirdEyeInviteCard variant="member" onNotNow={() => {}} />);

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Ask an admin to connect" }));
    });

    expect(screen.getByText(/Couldn’t copy/)).toBeInTheDocument();
    const note = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Note for your admin" });
    expect(note.value).toContain(`${window.location.origin}/settings/integrations?tab=accounts`);
  });

  it("gives every action a touch target of at least 44px", () => {
    render(<ThirdEyeInviteCard variant="connect" onNotNow={() => {}} onSendAnyway={() => {}} />);
    for (const name of ["Connect Zof", "Not now", "Send to the agent instead"]) {
      const action = screen.queryByRole("link", { name }) ?? screen.getByRole("button", { name });
      expect(action).toHaveClass("min-h-11");
    }
  });

  it("can send the message to the agent instead, so it is never a dead end", () => {
    const onSendAnyway = vi.fn();
    render(<ThirdEyeInviteCard variant="server" onNotNow={() => {}} onSendAnyway={onSendAnyway} />);
    fireEvent.click(screen.getByRole("button", { name: "Send to the agent instead" }));
    expect(onSendAnyway).toHaveBeenCalledOnce();
  });

  it("shows no actions until the viewer's admin role is known", () => {
    render(<ThirdEyeInviteCard variant={null} onNotNow={() => {}} onSendAnyway={() => {}} />);
    expect(
      screen.getByRole("heading", { name: "Add a third eye before you ship" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("calls Not now", () => {
    const onNotNow = vi.fn();
    render(<ThirdEyeInviteCard variant="connect" onNotNow={onNotNow} />);
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(onNotNow).toHaveBeenCalledOnce();
  });

  it("collapses to one muted line", () => {
    render(<ThirdEyeInviteCard variant="connect" collapsed onNotNow={() => {}} />);
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Not now" })).not.toBeInTheDocument();
    expect(screen.getByText("Zof isn’t connected in this room yet.")).toHaveClass(
      "text-muted-foreground",
    );
  });

  it("waves once on first appearance", () => {
    vi.useFakeTimers();
    stubReducedMotion(false);
    const { container } = render(<ThirdEyeInviteCard variant="member" onNotNow={() => {}} />);
    expect(arm(container)).toHaveAttribute("data-waving", "true");
    act(() => vi.advanceTimersByTime(1400));
    expect(arm(container)).toHaveAttribute("data-waving", "false");
  });

  it("does not wave under reduced motion", () => {
    stubReducedMotion(true);
    const { container } = render(<ThirdEyeInviteCard variant="member" onNotNow={() => {}} />);
    expect(arm(container)).toHaveAttribute("data-waving", "false");
  });
});
