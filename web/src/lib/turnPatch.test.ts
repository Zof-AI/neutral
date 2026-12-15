import { describe, expect, it } from "vitest";
import type { RoomAgentFileChange } from "./conversationItems";
import { turnReview } from "./turnPatch";

const PATCH =
  "@@ -1,3 +1,4 @@\n def receipt(order):\n-    total = 0\n+    key = order.id\n+    total = 0\n     return total\n";

const change = (fields: Partial<RoomAgentFileChange>): RoomAgentFileChange => ({
  path: "checkout/receipt.py",
  change: "modified",
  added: 2,
  removed: 1,
  patch: PATCH,
  truncated: false,
  ...fields,
});

function only(fields: Partial<RoomAgentFileChange>) {
  const { files, contents } = turnReview([change(fields)]);
  return { file: files[0]!, content: contents.get("checkout/receipt.py")! };
}

describe("turnReview", () => {
  it("reads a modified file's removed and added lines", () => {
    const { file, content } = only({});
    expect(file).toMatchObject({ change: "modified", additions: 2, deletions: 1 });
    expect(content.status === "ready" && content.fileDiff.hunks).toMatchObject([
      { additionStart: 1, additionLines: 2, deletionLines: 1 },
    ]);
  });

  it("reads new and deleted files", () => {
    const added = only({ change: "added", patch: "@@ -0,0 +1,1 @@\n+hello\n" });
    expect(added.content.status === "ready" && added.content.fileDiff.type).toBe("new");
    const deleted = only({ change: "deleted", patch: "@@ -1,1 +0,0 @@\n-hello\n" });
    expect(deleted.content.status === "ready" && deleted.content.fileDiff.type).toBe("deleted");
  });

  it("shows a cut patch up to its last whole line, and says so", () => {
    const cut = PATCH.slice(0, PATCH.indexOf("key") + 2);
    const { file, content } = only({ patch: cut, truncated: true });
    expect(file.notes).toEqual(["Shown in part"]);
    expect(content.status === "ready" && content.fileDiff.hunks).toMatchObject([
      { additionLines: 0, deletionLines: 1 },
    ]);
  });

  it("claims no unchanged lines when a rewrite is cut inside its removed lines", () => {
    const { content } = only({ patch: "@@ -1,3 +1,3 @@\n-one\n-two\n-thr", truncated: true });
    expect(content.status === "ready" && content.fileDiff.hunks).toMatchObject([
      { collapsedBefore: 0, additionLines: 0, deletionLines: 2 },
    ]);
  });

  it("says when a file has no text to show", () => {
    expect(only({ patch: "" }).content).toMatchObject({ status: "unavailable" });
    expect(only({ patch: "@@ -1 +1", truncated: true }).content.status).toBe("unavailable");
  });
});
