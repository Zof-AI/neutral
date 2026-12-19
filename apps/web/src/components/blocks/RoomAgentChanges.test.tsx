import type { ComponentProps } from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { BubbleView } from "@/components/chat/chatBubbleParts";
import { BlockStream } from "@/lib/blockStream";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { parseEvent } from "@/lib/sse";
import { FileViewerContext } from "@/shell/FileViewerContext";

// The diff library draws in a worker, which jsdom doesn't have.
vi.mock("@/shell/TurnDiffReview", () => ({ TurnDiffReview: () => null }));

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

function blocksFrom(source: "history" | "live") {
  return source === "history"
    ? itemsToBlocks([reply, changes])
    : new BlockStream().reduceSync(
        [reply, changes].flatMap((item) => parseEvent("response.output_item.done", { item }) ?? []),
      );
}

type ViewerContext = ComponentProps<typeof FileViewerContext.Provider>["value"];
const viewerWith = (openTurnChanges?: (turn: string, path?: string) => void) =>
  ({ openTurnChanges }) as unknown as ViewerContext;

function renderCard(openTurnChanges?: (turn: string, path?: string) => void) {
  const bubble = buildBubbles(blocksFrom("history"), null)[1]!;
  const viewer = viewerWith(openTurnChanges);
  render(
    <FileViewerContext.Provider value={viewer}>
      <BubbleView bubble={bubble} />
    </FileViewerContext.Provider>,
  );
}

it.each(["history", "live"] as const)("cards the files from %s under the agent's reply", (from) => {
  const bubbles = buildBubbles(blocksFrom(from), null);
  expect(bubbles.map((bubble) => bubble.kind)).toEqual(["assistant", "room_agent_changes"]);
  render(<BubbleView bubble={bubbles[1]!} />);
  const card = screen.getByRole("group", { name: "Codex edited 2 files" });
  expect(card).toHaveTextContent("Codex edited 2 files+2 −1");
  expect(
    within(card).getByRole("button", { name: "checkout/receipt.py, 2 added, 1 removed" }),
  ).toHaveTextContent("checkout/receipt.py+2 −1");
});

it("opens the turn in the Changes tab, at the file chosen", () => {
  const open = vi.fn();
  renderCard(open);
  fireEvent.click(screen.getByRole("button", { name: "View changes" }));
  fireEvent.click(screen.getByRole("button", { name: /receipt\.py/ }));
  expect(open.mock.calls).toEqual([
    ["evt_changes", undefined],
    ["evt_changes", "checkout/receipt.py"],
  ]);
});

it("opens the turn over the screen where there is no tabs sidebar", async () => {
  renderCard();
  fireEvent.click(screen.getByRole("button", { name: "View changes" }));
  expect(await screen.findByRole("dialog", { name: "Codex's changes" })).toBeInTheDocument();
});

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

const withheld = {
  ...changes,
  resource: {
    agent_key: "codex",
    agent_name: "Codex",
    files: [],
    file_count: 2,
    added: 2,
    removed: 1,
    contents_withheld: true,
  },
};

it.each(["history", "live"] as const)(
  "counts the files from %s without offering their diff when the server withholds it",
  (from) => {
    const blocks =
      from === "history"
        ? itemsToBlocks([reply, withheld])
        : new BlockStream().reduceSync(
            [reply, withheld].flatMap(
              (item) => parseEvent("response.output_item.done", { item }) ?? [],
            ),
          );
    const bubble = buildBubbles(blocks, null)[1]!;
    const viewer = viewerWith(vi.fn());
    render(
      <FileViewerContext.Provider value={viewer}>
        <BubbleView bubble={bubble} />
      </FileViewerContext.Provider>,
    );
    const card = screen.getByRole("group", { name: "Codex edited 2 files" });
    expect(card).toHaveTextContent("+2 −1");
    expect(within(card).queryByRole("button")).toBeNull();
    expect(within(card).queryAllByRole("listitem")).toEqual([]);
  },
);
