import { describe, expect, it } from "vitest";
import {
  atMessageStart,
  chipSpans,
  leadingZofAddress,
  routedTagSpans,
  taggedAgentTurns,
  zofRoutesAt,
  ZOF_ADDRESS,
  type RoomTags,
} from "./roomTags";

const codex = { key: "codex", name: "Codex", harness: "codex-native", isDefault: true };
const claude = { key: "claude", name: "Claude Code", harness: "claude-native" };
// A native session with no room: /members still lists the session's own agent.
const solo: RoomTags = { zof: true, native: true, agents: [codex] };
const room: RoomTags = { zof: true, native: true, agents: [codex, claude] };

const shown = (spans: { start: number; end: number; kind: string }[], text: string) =>
  spans.map((span) => `${span.kind}:${text.slice(span.start, span.end)}`);
const routed = (text: string, tags: RoomTags) => shown(routedTagSpans(text, tags), text);
const chips = (text: string, tags: RoomTags) => shown(chipSpans(text, tags), text);

describe("ZOF_ADDRESS", () => {
  it("matches only a leading @zof, as the server does", () => {
    expect(ZOF_ADDRESS.test("@Zof check this")).toBe(true);
    expect(ZOF_ADDRESS.test("  @zof, why?")).toBe(true);
    expect(ZOF_ADDRESS.test("hi @Zof")).toBe(false);
    expect(ZOF_ADDRESS.test("@Zoffy")).toBe(false);
  });
});

describe("atMessageStart and leadingZofAddress", () => {
  it("find a tag only where nothing but whitespace comes before", () => {
    expect(atMessageStart("  \n@", 3)).toBe(true);
    expect(atMessageStart("hi @", 3)).toBe(false);
    expect(leadingZofAddress("  @zof: hi")).toEqual({ start: 2, end: 6 });
    expect(leadingZofAddress("say @Zof")).toBeNull();
  });
});

// Cases from tests/server/test_zof_agent_tags.py, which direct_question decides.
describe("routedTagSpans in a session without added agents", () => {
  it.each([
    ["@zof hello", "zof:@zof"],
    ["hi @zof", "zof:@zof"],
    ["hi @Zof!", "zof:@Zof"],
    ["what do you think, @zof?", "zof:@zof"],
    ["thanks @zof.", "zof:@zof"],
  ])("routes %j to Zof", (text, tag) => {
    expect(routed(text, solo)).toEqual([tag]);
  });

  it.each([
    "@codex ask @zof about retries",
    "@claude hello @zof",
    "mail me at ada@zof.ai",
    "see @zof.ai for docs",
    "@zofbot hello",
    "hello",
  ])("leaves %j off Zof's route", (text) => {
    expect(routed(text, solo)).toEqual([]);
  });

  it("routes nothing to Zof where the server can't", () => {
    expect(routed("@zof hello", { ...solo, native: false })).toEqual([]);
    expect(routed("@zof hello", { ...solo, zof: false })).toEqual([]);
  });

  it("routes the first @zof only, after a reply quote too", () => {
    expect(routed("> earlier words\n\nwhat about this @zof? and @zof", solo)).toEqual(["zof:@zof"]);
  });

  it("never treats an agent tag as routed outside a room", () => {
    expect(routed("@Codex fix it. @Claude look", solo)).toEqual([]);
  });
});

describe("routedTagSpans in a room with added agents", () => {
  it("routes the turns the room splits, in order", () => {
    expect(routed("@Claude fix it. @Zof check this", room)).toEqual(["agent:@Claude", "zof:@Zof"]);
  });

  it("keeps a room-routed message's mid-sentence @zof as text", () => {
    expect(routed("@Claude ask @zof about it", room)).toEqual(["agent:@Claude"]);
  });

  it("hands a lone default-agent or Zof tag back to the direct path", () => {
    expect(routed("@Codex hi", room)).toEqual([]);
    expect(routed("@Codex ask @zof", room)).toEqual([]);
    expect(routed("@Zof hello", room)).toEqual(["zof:@Zof"]);
    expect(routed("hi @zof", room)).toEqual(["zof:@zof"]);
  });

  it("routes nothing for a lone absent agent", () => {
    const codexPair: RoomTags = {
      ...room,
      agents: [codex, { key: "codex-2", name: "Codex 2", harness: "codex-native" }],
    };
    expect(routed("@Claude hi", codexPair)).toEqual([]);
  });
});

describe("chipSpans", () => {
  it.each([
    ["inline code", "try `@zof hi` here"],
    ["an indented code block", "intro\n\n    hi @zof"],
    ["a tilde fence", "~~~\nhi @zof\n~~~"],
    ["a backtick fence", "```\nhi @zof\n```"],
  ])("never chips a tag inside %s", (_label, text) => {
    expect(routed(text, solo)).toEqual(["zof:@zof"]);
    expect(chips(text, solo)).toEqual([]);
  });

  it("never chips a tag inside a session marker's title", () => {
    const text = '@Claude look at [Session: "Fix. @Codex now" id=s_fix subagent=no]';
    expect(routed(text, room)).toEqual(["agent:@Claude", "agent:@Codex"]);
    expect(chips(text, room)).toEqual(["agent:@Claude"]);
  });
});

describe("zofRoutesAt", () => {
  it("offers Zof wherever an @Zof there would reach it", () => {
    expect(zofRoutesAt("@", 0, 1, solo)).toBe(true);
    expect(zofRoutesAt("hi @", 3, 4, solo)).toBe(true);
    expect(zofRoutesAt("@codex ask @", 11, 12, solo)).toBe(false);
    expect(zofRoutesAt("@Claude fix it. @", 16, 17, room)).toBe(true);
    expect(zofRoutesAt("hi @", 3, 4, { ...solo, native: false })).toBe(false);
  });
});

describe("named agents", () => {
  const named = {
    key: "menu-finisher",
    name: "Claude Code · Menu finisher",
    harness: "claude-native",
  };

  it("answers to its name as typed and its key, and to its kind-dash-name without a space", () => {
    const tags: RoomTags = { ...room, agents: [codex, named] };
    for (const tag of ["@Menu finisher", "@menu-finisher"]) {
      expect(routed(`${tag}, add a test.`, tags)).toEqual([`agent:${tag}`]);
    }
    const tests = { key: "tests", name: "Claude Code · tests", harness: "claude-native" };
    expect(routed("@Claude-tests, go.", { ...room, agents: [codex, tests] })).toEqual([
      "agent:@Claude-tests",
    ]);
  });

  it("never takes a plain agent's dashed tag", () => {
    const review = {
      key: "code-review",
      name: "Claude Code · Code review",
      harness: "claude-native",
    };
    expect(taggedAgentTurns("@claude-code review this", [codex, claude, review])).toEqual([
      { key: "claude", text: "@claude-code review this" },
    ]);
  });

  it("leaves its kind's own tags to the unnamed agent", () => {
    const tags: RoomTags = { ...room, agents: [{ ...claude, isDefault: true }, named] };
    const text = "@Menu finisher, go. @Claude, review.";
    expect(taggedAgentTurns(text, tags.agents).map((turn) => turn.key)).toEqual([
      "menu-finisher",
      "claude",
    ]);
    expect(taggedAgentTurns("@Claude, go.", [codex, named])).toEqual([]);
  });
});
