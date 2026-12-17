import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AnyBlock, BlockContext } from "@/lib/blocks";
import { isThirdEyeNudgeDismissed } from "@/lib/zofThirdEye";
import {
  addThirdEyeInvite,
  registerThirdEyeForward,
  useZofThirdEyeStore,
} from "@/store/zofThirdEyeStore";
import { ThirdEyeInviteBubble, ZofThirdEyeRoom } from "./ZofThirdEyeRoom";

const mocks = vi.hoisted(() => ({ admin: false as boolean | null }));
vi.mock("@/hooks/useZofThirdEyeVariant", () => ({ useThirdEyeAdmin: () => mocks.admin }));

const NUDGE = /Want a third eye on this before you ship\?/;

const ctx = (turn: number): BlockContext => ({
  agent: null,
  depth: 0,
  turn,
  timestamp: turn,
  responseId: `r${turn}`,
  itemId: `i${turn}`,
});

const user = (turn: number): AnyBlock => ({
  type: "user_message",
  ctx: ctx(turn),
  content: [{ type: "input_text", text: "add multiply" }],
});

const edit = (turn: number): AnyBlock => ({
  type: "tool_group",
  ctx: ctx(turn),
  iteration: 0,
  executions: [
    {
      name: "Write",
      arguments: { file_path: "calc.py", content: "def multiply(a, b):\n    return a * b\n" },
      argsSummary: "calc.py",
      callId: `c${turn}`,
      agentName: "coder",
      executedBy: "server",
      output: "ok",
    },
  ],
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  useZofThirdEyeStore.setState({ invites: {} });
});

describe("ThirdEyeInviteBubble", () => {
  function inviteId(room: string) {
    return useZofThirdEyeStore.getState().invites[room]![0]!.id;
  }

  it("shows the person's unsent message and the card in Zof's place", () => {
    act(() => addThirdEyeInvite("room-a", "@Zof test this change", "server"));
    render(<ThirdEyeInviteBubble sessionId="room-a" inviteId={inviteId("room-a")} />);

    expect(screen.getByText("@Zof test this change")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Set up Zof" })).toBeInTheDocument();
  });

  it("offers Connect to an admin and Ask an admin to a member", () => {
    act(() => addThirdEyeInvite("room-a", "@Zof hi", "connection"));
    mocks.admin = true;
    const { unmount } = render(
      <ThirdEyeInviteBubble sessionId="room-a" inviteId={inviteId("room-a")} />,
    );
    expect(screen.getByRole("link", { name: "Connect Zof" })).toBeInTheDocument();
    unmount();

    mocks.admin = false;
    render(<ThirdEyeInviteBubble sessionId="room-a" inviteId={inviteId("room-a")} />);
    expect(screen.getByRole("button", { name: "Ask an admin to connect" })).toBeInTheDocument();
  });

  it("shows no actions while the admin role is loading", () => {
    act(() => addThirdEyeInvite("room-a", "@Zof hi", "connection"));
    mocks.admin = null;
    render(<ThirdEyeInviteBubble sessionId="room-a" inviteId={inviteId("room-a")} />);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("collapses the card on Not now", () => {
    act(() => addThirdEyeInvite("room-a", "@Zof hi", "server"));
    render(<ThirdEyeInviteBubble sessionId="room-a" inviteId={inviteId("room-a")} />);

    fireEvent.click(screen.getByRole("button", { name: "Not now" }));

    expect(screen.queryByRole("link", { name: "Set up Zof" })).not.toBeInTheDocument();
    expect(screen.getByText("Zof isn’t connected in this room yet.")).toBeInTheDocument();
  });

  it("sends the original message to the agent instead and removes the card", () => {
    const forward = vi.fn();
    const unregister = registerThirdEyeForward("room-a", forward);
    act(() => addThirdEyeInvite("room-a", "@Zof hi", "server"));
    render(<ThirdEyeInviteBubble sessionId="room-a" inviteId={inviteId("room-a")} />);

    fireEvent.click(screen.getByRole("button", { name: "Send to the agent instead" }));

    expect(forward).toHaveBeenCalledWith("@Zof hi");
    expect(useZofThirdEyeStore.getState().invites["room-a"]).toEqual([]);
    expect(screen.queryByText("@Zof hi")).not.toBeInTheDocument();
    unregister();
  });
});

describe("ThirdEyeInviteBubble from the @ menu", () => {
  it("shows only the card when Zof was picked with no message to send", () => {
    act(() => addThirdEyeInvite("room-a", "", "server"));
    const id = useZofThirdEyeStore.getState().invites["room-a"]![0]!.id;
    const { container } = render(<ThirdEyeInviteBubble sessionId="room-a" inviteId={id} />);

    expect(screen.getByRole("link", { name: "Set up Zof" })).toBeInTheDocument();
    expect(container.querySelector(".is-user")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Send to the agent instead" }),
    ).not.toBeInTheDocument();
  });
});

describe("ZofThirdEyeRoom nudge", () => {
  it("shows once under the first reply that changed files", () => {
    render(
      <ZofThirdEyeRoom conversationId="room-a" blocks={[user(1), edit(1)]} showsWorking={false} />,
    );
    expect(screen.getByText(NUDGE)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
  });

  it("shows under a Codex room's reply loaded from history", () => {
    // Codex fileChange as history hydrates it: apply_patch call, output in its own block.
    const codexEdit: AnyBlock = {
      type: "tool_group",
      ctx: ctx(1),
      iteration: 0,
      executions: [
        {
          name: "apply_patch",
          arguments: {
            changes: [
              {
                path: "/repo/calc.py",
                kind: { type: "update" },
                diff: "@@ -1 +1,3 @@\n+def multiply(a, b):\n+    return a * b\n",
              },
            ],
          },
          argsSummary: "",
          callId: "call_1",
          agentName: "codex",
          executedBy: "server",
          output: null,
        },
      ],
    };
    const output: AnyBlock = {
      type: "tool_result",
      ctx: ctx(1),
      name: "",
      callId: "call_1",
      agentName: "",
      output: "update /repo/calc.py",
    };
    render(
      <ZofThirdEyeRoom
        conversationId="room-a"
        blocks={[user(1), codexEdit, output]}
        showsWorking={false}
      />,
    );
    expect(screen.getByText(NUDGE)).toBeInTheDocument();
  });

  it("is not shown while a turn is running", () => {
    render(<ZofThirdEyeRoom conversationId="room-a" blocks={[user(1), edit(1)]} showsWorking />);
    expect(screen.queryByText(NUDGE)).not.toBeInTheDocument();
  });

  it("is not shown again after the room moves on", () => {
    render(
      <ZofThirdEyeRoom
        conversationId="room-a"
        blocks={[user(1), edit(1), user(2), edit(2)]}
        showsWorking={false}
      />,
    );
    expect(screen.queryByText(NUDGE)).not.toBeInTheDocument();
  });

  it("stays dismissed for the room", () => {
    const blocks = [user(1), edit(1)];
    const { unmount } = render(
      <ZofThirdEyeRoom conversationId="room-a" blocks={blocks} showsWorking={false} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(NUDGE)).not.toBeInTheDocument();
    expect(isThirdEyeNudgeDismissed("room-a")).toBe(true);
    unmount();

    render(<ZofThirdEyeRoom conversationId="room-a" blocks={blocks} showsWorking={false} />);
    expect(screen.queryByText(NUDGE)).not.toBeInTheDocument();

    cleanup();
    render(<ZofThirdEyeRoom conversationId="room-b" blocks={blocks} showsWorking={false} />);
    expect(screen.getByText(NUDGE)).toBeInTheDocument();
  });
});
