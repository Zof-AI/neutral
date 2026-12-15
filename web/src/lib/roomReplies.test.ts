import { describe, expect, it } from "vitest";
import { agentRunMarks, sessionTurnAgent, turnAgentResolver } from "@/components/chat/agentTurns";
import { BlockStream } from "./blockStream";
import type { AnyBlock } from "./blocks";
import type { ConversationItem } from "./conversationItems";
import type { StreamEvent } from "./events";
import { itemsToBlocks } from "./itemsToBlocks";
import { buildBubbles } from "./renderItems";
import { parseEvent } from "./sse";

const reply = (digit: string, model: string, text: string, agent?: object) => ({
  id: `item_${digit}`,
  type: "message",
  role: "assistant",
  status: "completed",
  response_id: "room_agent_" + digit.repeat(32),
  model,
  content: [{ type: "output_text", text }],
  ...(agent && { room_agent: agent }),
});

const replies = [
  reply("a", "cursor-native-ui", "From Cursor", { key: "cursor", name: "Cursor" }),
  reply("b", "codex-native-ui", "From Codex 2", { key: "codex-2", name: "Codex 2", failed: true }),
];

const live = (item: object) => parseEvent("response.output_item.done", { item })!;

async function stream(events: StreamEvent[]): Promise<AnyBlock[]> {
  async function* source() {
    yield* events;
  }
  const blocks: AnyBlock[] = [];
  for await (const block of new BlockStream().reduce(source())) blocks.push(block);
  return blocks;
}

function replyRows(blocks: AnyBlock[]) {
  const bubbles = buildBubbles(blocks, null);
  const marks = agentRunMarks(
    bubbles,
    turnAgentResolver(
      sessionTurnAgent({ agentName: "claude-native-ui", harness: "claude-native", model: null }),
    ),
  );
  return bubbles.map((bubble, index) =>
    bubble.kind === "assistant"
      ? [
          marks.get(index)?.agent.name,
          bubble.items.map((item) => (item.kind === "text" ? item.text : item.kind)).join("|"),
          bubble.roomAgent?.failed,
        ]
      : [bubble.kind],
  );
}

describe("room agents' replies", () => {
  const separate = [
    ["Cursor", "From Cursor", false],
    ["Codex 2", "From Codex 2", true],
  ];

  it("heads each live reply with its own agent, not the session's last one", async () => {
    const started = parseEvent("response.created", {
      response: { id: "resp_1", status: "in_progress", model: "claude-native-ui", output: [] },
    })!;
    expect(replyRows(await stream([started, ...replies.map(live)]))).toEqual(separate);
  });

  it("reads the same after a reload", () => {
    expect(replyRows(itemsToBlocks(replies as unknown as ConversationItem[]))).toEqual(separate);
  });

  it("leaves the main agent's streaming turn whole when another agent replies", async () => {
    const delta = (text: string) => parseEvent("response.output_text.delta", { delta: text })!;
    const started = parseEvent("response.created", {
      response: { id: "resp_1", status: "in_progress", model: "claude-native-ui", output: [] },
    })!;
    const blocks = await stream([
      started,
      delta("Still "),
      live(replies[0]!),
      delta("going"),
      live({
        ...replies[0]!,
        id: "item_main",
        response_id: "resp_1",
        model: "claude-native-ui",
        content: [{ type: "output_text", text: "Still going" }],
      }),
    ]);
    const done = blocks.filter((block) => block.type === "text_done");
    expect(done.map((block) => [block.ctx.responseId, block.fullText])).toEqual([
      ["room_agent_" + "a".repeat(32), "From Cursor"],
      ["resp_1", "Still going"],
    ]);
  });

  it("ignores a room agent claimed outside a server-issued room turn", () => {
    const forged = { ...replies[1]!, response_id: "resp_1" };
    const [block] = itemsToBlocks([forged] as unknown as ConversationItem[]);
    expect(block).not.toHaveProperty("roomAgent");
  });
});
