import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { BubbleView } from "@/components/chat/chatBubbleParts";
import { BlockStream } from "@/lib/blockStream";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { parseEvent } from "@/lib/sse";
import { addedPatchLines } from "./RoomAgentChanges";

afterEach(cleanup);

// The default agent's chip keeps that agent's own turn id.
const turn = "codex_01a2";
const reply = {
  id: "msg_reply",
  response_id: turn,
  status: "completed",
  type: "message",
  role: "assistant",
  model: "codex-native-ui",
  content: [{ type: "output_text", text: "Receipt change is ready." }],
};
const changes = {
  id: "evt_changes",
  response_id: turn,
  status: "completed",
  type: "resource_event",
  event_type: "neutral.room_agent.changes",
  resource_type: "room_agent_changes",
  resource_id: "msg_reply",
  resource: {
    agent_key: "codex",
    agent_name: "Codex",
    files: [
      {
        path: "checkout/receipt.py",
        status: "modified",
        added: 2,
        removed: 1,
        patch:
          "@@ -1,3 +1,4 @@\n def receipt(order):\n-    total = 0\n+    key = order.id\n+    total = 0\n",
        truncated: true,
      },
      { path: "checkout/empty.py", status: "added", added: 0, removed: 0, patch: "" },
    ],
  },
};

it("keeps a patch's added lines without their marks", () => {
  expect(addedPatchLines("+++ b/a.py\n@@ -1 +1,2 @@\n x\n+y\n-z\n+ w")).toBe("y\n w");
});

it.each(["history", "live"] as const)(
  "shows the files from %s as chips under the agent's reply",
  (source) => {
    const blocks =
      source === "history"
        ? itemsToBlocks([reply, changes])
        : new BlockStream().reduceSync(
            [reply, changes].flatMap(
              (item) => parseEvent("response.output_item.done", { item }) ?? [],
            ),
          );
    const bubbles = buildBubbles(blocks, null);
    expect(bubbles.map((bubble) => bubble.kind)).toEqual(["assistant", "room_agent_changes"]);
    render(<BubbleView bubble={bubbles[1]!} />);
    expect(screen.getByRole("group", { name: "Files changed by Codex" })).toBeInTheDocument();
    const [chip, empty] = screen.getAllByTestId("room-agent-file");
    expect(chip).toHaveTextContent("checkout/receipt.py+2−1");
    expect(empty).toHaveTextContent("checkout/empty.py+0");
    expect(empty).toBeDisabled();
    expect(screen.queryByTestId("room-agent-patch")).toBeNull();

    fireEvent.click(chip!);
    expect(chip).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("room-agent-patch").textContent).toBe(
      "    key = order.id\n    total = 0",
    );
    expect(screen.getByText("The change is longer than shown here.")).toBeInTheDocument();
  },
);

it.each([
  { response_id: "" },
  { id: "" },
  { event_type: "session.resource.created" },
  { resource_type: "zof_check" },
  { resource: { files: [] } },
  { resource: { files: [{ path: "" }] } },
  { resource: null },
])("skips malformed or unrelated change records", (fields) => {
  const record = { ...changes, ...fields };
  expect(itemsToBlocks([record])).toEqual([]);
  expect(parseEvent("response.output_item.done", { item: record })).toBeNull();
});
