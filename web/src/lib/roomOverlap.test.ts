import { describe, expect, it } from "vitest";
import { overlapWarning } from "./roomOverlap";

const agents = [
  { key: "claude", name: "Claude Code", harness: "claude-native", isDefault: true },
  { key: "codex", name: "Codex", harness: "codex-native" },
];

describe("overlapWarning", () => {
  it("warns when a tag sends an agent into a file another agent is changing", () => {
    expect(
      overlapWarning("@Codex, fix web/src/pay.ts.", agents, { claude: ["web/src/pay.ts"] }),
    ).toBe("Claude Code is already changing web/src/pay.ts.");
  });

  it("matches a bare file name and a folder", () => {
    const paths = { claude: ["web/src/pay.ts", "api/x.py"] };
    expect(overlapWarning("@Codex look at pay.ts", agents, paths)).toBe(
      "Claude Code is already changing web/src/pay.ts.",
    );
    expect(overlapWarning("@Codex, tidy web/src/ please", agents, paths)).toBe(
      "Claude Code is already changing files in web/src.",
    );
  });

  it("says nothing without a named path, a tag, or another agent's change", () => {
    const paths = { claude: ["web/src/pay.ts"], codex: ["api/x.py"] };
    expect(overlapWarning("@Codex, make checkout faster", agents, paths)).toBeNull();
    expect(overlapWarning("fix web/src/pay.ts", agents, paths)).toBeNull();
    // Codex changing its own file is not an overlap.
    expect(overlapWarning("@Codex, finish api/x.py", agents, paths)).toBeNull();
    expect(overlapWarning("@Codex, fix web/src/pay.ts", agents, {})).toBeNull();
  });

  it("checks each tagged turn against the other agents", () => {
    const paths = { codex: ["api/x.py"] };
    expect(overlapWarning("@Codex, go. @Claude Code, fix api/x.py", agents, paths)).toBe(
      "Codex is already changing api/x.py.",
    );
  });
});
