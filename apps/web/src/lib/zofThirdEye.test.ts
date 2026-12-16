import { afterEach, describe, expect, it, vi } from "vitest";
import type { AnyBlock, BlockContext } from "./blocks";
import {
  addressesZof,
  adminConnectNote,
  dismissThirdEyeNudge,
  firstFileChangeIsLatestTurn,
  isThirdEyeNudgeDismissed,
  thirdEyeAnchor,
  thirdEyeSituation,
  thirdEyeVariant,
  withThirdEyeInvites,
  zofThirdEyeSend,
} from "./zofThirdEye";

const ctx = (turn: number): BlockContext => ({
  agent: null,
  depth: 0,
  turn,
  timestamp: turn,
  responseId: `r${turn}`,
  itemId: `i${turn}`,
});

const user = (turn: number, text = "do it"): AnyBlock => ({
  type: "user_message",
  ctx: ctx(turn),
  content: [{ type: "input_text", text }],
});

const edit = (turn: number, output: string | null = "ok"): AnyBlock => ({
  type: "tool_group",
  ctx: ctx(turn),
  iteration: 0,
  executions: [
    {
      name: "Edit",
      arguments: { file_path: "calc.py", old_string: "a", new_string: "b" },
      argsSummary: "calc.py",
      callId: `c${turn}`,
      agentName: "coder",
      executedBy: "server",
      output,
    },
  ],
});

const result = (turn: number): AnyBlock => ({
  type: "tool_result",
  ctx: ctx(turn),
  name: "",
  callId: `c${turn}`,
  agentName: "",
  output: "update /repo/calc.py",
});

// The shape codex_native/forwarder.py `_file_change_tool_call` posts for a Codex fileChange.
const codexFileChange = (turn: number): AnyBlock => ({
  type: "tool_group",
  ctx: ctx(turn),
  iteration: 0,
  executions: [
    {
      name: "apply_patch",
      arguments: {
        changes: [
          {
            path: "/repo/calc.py",
            kind: { type: "update" },
            diff: "@@ -1 +1,3 @@\n def add(a, b):\n+def multiply(a, b):\n+    return a * b\n",
          },
        ],
      },
      argsSummary: "calc.py",
      callId: `c${turn}`,
      agentName: "codex",
      executedBy: "server",
      output: null,
    },
  ],
});

const turnDiff = (turn: number, output: string): AnyBlock => ({
  type: "tool_group",
  ctx: ctx(turn),
  iteration: 0,
  executions: [
    {
      name: "turn_diff",
      arguments: {},
      argsSummary: "",
      callId: `d${turn}`,
      agentName: "codex",
      executedBy: "server",
      output,
    },
  ],
});

const read = (turn: number): AnyBlock => ({
  type: "tool_group",
  ctx: ctx(turn),
  iteration: 0,
  executions: [
    {
      name: "Read",
      arguments: { file_path: "calc.py" },
      argsSummary: "calc.py",
      callId: `r${turn}`,
      agentName: "coder",
      executedBy: "server",
      output: "text",
    },
  ],
});

describe("addressesZof", () => {
  it.each(["@Zof test this", "  @Zof, check", "@zof", "@ZOF: hi", "@Zof!", "@zof?"])(
    "matches %j",
    (text) => expect(addressesZof(text)).toBe(true),
  );

  it.each(["@zofia hi", "hi @Zof", "email@zof.ai", "@zof.ai", "@Zofbot test", ""])(
    "does not match %j",
    (text) => expect(addressesZof(text)).toBe(false),
  );
});

describe("thirdEyeSituation", () => {
  const unset = { zofListed: false, consoleEnabled: false, personal: null, roomZof: false };

  it("never intercepts while any needed fact is unknown", () => {
    expect(thirdEyeSituation({ ...unset, zofListed: null })).toBeNull();
    expect(thirdEyeSituation({ ...unset, consoleEnabled: null })).toBeNull();
    expect(thirdEyeSituation({ ...unset, consoleEnabled: true, personal: null })).toBeNull();
  });

  it("lets the turn through when Zof is set up on the server", () => {
    expect(thirdEyeSituation({ ...unset, zofListed: true })).toBeNull();
  });

  it("lets the turn through when the room says Zof answers there, e.g. by verification", () => {
    expect(thirdEyeSituation({ ...unset, roomZof: true })).toBeNull();
  });

  it("never intercepts while the room's members are unknown", () => {
    expect(thirdEyeSituation({ ...unset, roomZof: null })).toBeNull();
  });

  it("asks whoever runs the server to set Zof up when nothing is configured", () => {
    expect(thirdEyeSituation(unset)).toBe("server");
  });

  it("asks for a connection when this person isn't connected", () => {
    expect(thirdEyeSituation({ ...unset, consoleEnabled: true, personal: "disconnected" })).toBe(
      "connection",
    );
  });

  it("lets a connected person's turn through, since a workspace answer can still come", () => {
    expect(thirdEyeSituation({ ...unset, consoleEnabled: true, personal: "connected" })).toBeNull();
  });
});

describe("thirdEyeVariant", () => {
  it("offers setup for a server with nothing set up, whoever asks", () => {
    expect(thirdEyeVariant("server", null)).toBe("server");
    expect(thirdEyeVariant("server", true)).toBe("server");
  });

  it("offers Connect to an admin and Ask an admin to everyone else", () => {
    expect(thirdEyeVariant("connection", true)).toBe("connect");
    expect(thirdEyeVariant("connection", false)).toBe("member");
  });

  it("offers nothing until the admin role is known", () => {
    expect(thirdEyeVariant("connection", null)).toBeNull();
  });
});

describe("zofThirdEyeSend", () => {
  it("keeps an unanswerable @Zof message from the agent and shows the card", () => {
    const forward = vi.fn();
    const invite = vi.fn();
    const send = zofThirdEyeSend(forward, () => "connection", invite);

    send("@Zof test this change");

    expect(forward).not.toHaveBeenCalled();
    expect(invite).toHaveBeenCalledWith("@Zof test this change", "connection");
  });

  it("forwards when availability is unknown or Zof can answer", () => {
    const forward = vi.fn();
    const invite = vi.fn();
    zofThirdEyeSend(forward, () => null, invite)("@Zof test", undefined, undefined, undefined);

    expect(forward).toHaveBeenCalledWith("@Zof test", undefined, undefined, undefined);
    expect(invite).not.toHaveBeenCalled();
  });

  it("forwards messages not addressed to Zof, or with files or a reply quote", () => {
    const forward = vi.fn();
    const invite = vi.fn();
    const send = zofThirdEyeSend(forward, () => "server", invite);

    send("hello @Zof");
    send("@Zof look", [new File(["x"], "x.txt")]);
    send("@Zof look", undefined, { text: "quoted" } as never);

    expect(forward).toHaveBeenCalledTimes(3);
    expect(invite).not.toHaveBeenCalled();
  });
});

describe("firstFileChangeIsLatestTurn", () => {
  it("is false until an agent reply changes a file", () => {
    expect(firstFileChangeIsLatestTurn([])).toBe(false);
    expect(firstFileChangeIsLatestTurn([user(1), read(1)])).toBe(false);
  });

  it("is true while the first file change is in the latest turn", () => {
    expect(firstFileChangeIsLatestTurn([user(1), read(1), user(2), edit(2)])).toBe(true);
  });

  it("ignores an edit that has not finished", () => {
    expect(firstFileChangeIsLatestTurn([user(1), edit(1, null)])).toBe(false);
  });

  it("pairs a history call with its output in a separate tool_result block", () => {
    expect(firstFileChangeIsLatestTurn([user(1), edit(1, null), result(1)])).toBe(true);
  });

  it("detects a Codex fileChange, posted as apply_patch with its changes", () => {
    expect(firstFileChangeIsLatestTurn([user(1), codexFileChange(1), result(1)])).toBe(true);
  });

  it("detects Codex's end-of-turn diff for edits made through the shell", () => {
    expect(firstFileChangeIsLatestTurn([user(1), turnDiff(1, "diff --git a/calc.py")])).toBe(true);
    expect(firstFileChangeIsLatestTurn([user(1), turnDiff(1, "")])).toBe(false);
  });

  it("is false once the person has asked Zof after it, even locally", () => {
    const placed = withThirdEyeInvites([user(1), edit(1)], "room", [{ id: "inv", anchor: null }]);
    expect(firstFileChangeIsLatestTurn(placed)).toBe(false);
  });

  it("detects a room member agent's changes card", () => {
    const changes = (files: number): AnyBlock => ({
      type: "room_agent_changes",
      ctx: ctx(1),
      changes: {
        agentName: "Codex",
        files: Array.from({ length: files }, () => ({
          path: "calc.py",
          change: "modified",
          added: 2,
          removed: 0,
          patch: "+def multiply(a, b):",
          truncated: false,
        })),
      },
    });
    expect(firstFileChangeIsLatestTurn([user(1), changes(1)])).toBe(true);
    expect(firstFileChangeIsLatestTurn([user(1), changes(0)])).toBe(false);
  });

  it("is false once the room has moved past that turn", () => {
    expect(firstFileChangeIsLatestTurn([user(1), edit(1), user(2), edit(2)])).toBe(false);
  });
});

describe("nudge dismissal", () => {
  afterEach(() => window.localStorage.clear());

  it("persists per room", () => {
    expect(isThirdEyeNudgeDismissed("room-a")).toBe(false);
    dismissThirdEyeNudge("room-a");
    expect(isThirdEyeNudgeDismissed("room-a")).toBe(true);
    expect(isThirdEyeNudgeDismissed("room-b")).toBe(false);
  });
});

describe("adminConnectNote", () => {
  it("is a short note carrying the settings link", () => {
    const note = adminConnectNote("https://neutral.example/settings/integrations");
    expect(note).toContain("https://neutral.example/settings/integrations");
    expect(note.length).toBeLessThan(240);
  });
});

describe("withThirdEyeInvites", () => {
  const blocks = [user(1), edit(1), user(2)];

  it("keeps each invite after the block that was last when it was made", () => {
    const placed = withThirdEyeInvites(blocks, "room", [
      { id: "inv-1", anchor: thirdEyeAnchor(blocks.slice(0, 2)) },
    ]);
    expect(placed.map((block) => block.type)).toEqual([
      "user_message",
      "tool_group",
      "zof_third_eye",
      "user_message",
    ]);
  });

  it("puts an invite with no anchor in the transcript last", () => {
    const placed = withThirdEyeInvites(blocks, "room", [{ id: "inv-1", anchor: null }]);
    expect(placed.at(-1)?.type).toBe("zof_third_eye");
  });

  it("returns the same blocks when there is nothing to place", () => {
    expect(withThirdEyeInvites(blocks, "room", [])).toBe(blocks);
  });
});
