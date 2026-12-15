import type { FileDiffMetadata } from "@pierre/diffs";
import type { DiffReviewContent } from "@/components/diff-review/reviewItems";
import { reviewFile, type DiffReviewFile } from "@/components/diff-review/diffReviewModel";
import type { RoomAgentFileChange } from "./conversationItems";
import { patchFileDiffs } from "./patchFileDiffs";

const HUNK = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/;

/**
 * A cut patch's whole lines, with its last hunk's counts matching what is left, since the
 * diff parser needs both to agree.
 */
function closeCutPatch(patch: string): string {
  const lines = patch.slice(0, patch.lastIndexOf("\n") + 1).split("\n");
  lines.pop();
  const start = lines.findLastIndex((line) => HUNK.test(line));
  if (start < 0) return "";
  const [, oldStart, newStart, context] = HUNK.exec(lines[start]!)!;
  const body = lines.slice(start + 1);
  const count = (marks: string) => body.filter((line) => marks.includes(line[0] ?? " ")).length;
  if (body.length === 0) lines.length = start;
  else lines[start] = `@@ -${oldStart},${count(" -")} +${newStart},${count(" +")} @@${context}`;
  return lines.length > 0 ? `${lines.join("\n")}\n` : "";
}

function fileDiffOf(file: RoomAgentFileChange): FileDiffMetadata | null {
  const hunks = file.truncated ? closeCutPatch(file.patch) : file.patch;
  if (!hunks) return null;
  const header = [
    `diff --git a/${file.path} b/${file.path}`,
    ...(file.change === "added" ? ["new file mode 100644"] : []),
    ...(file.change === "deleted" ? ["deleted file mode 100644"] : []),
    `--- ${file.change === "added" ? "/dev/null" : `a/${file.path}`}`,
    `+++ ${file.change === "deleted" ? "/dev/null" : `b/${file.path}`}`,
  ];
  try {
    return patchFileDiffs(`${header.join("\n")}\n${hunks}`)[0] ?? null;
  } catch {
    return null;
  }
}

/** One turn's changed files as the diff review shows them, from the patches kept with the turn. */
export function turnReview(files: readonly RoomAgentFileChange[]): {
  files: DiffReviewFile[];
  contents: Map<string, DiffReviewContent>;
} {
  const contents = new Map<string, DiffReviewContent>();
  const reviewed = files.map((file) => {
    const fileDiff = fileDiffOf(file);
    contents.set(
      file.path,
      fileDiff
        ? { status: "ready", fileDiff }
        : { status: "unavailable", message: "No text changes to show." },
    );
    return {
      ...reviewFile(file.path, file.change, { additions: file.added, deletions: file.removed }),
      ...(file.truncated && { notes: ["Only the first part is shown"] }),
    };
  });
  return { files: reviewed, contents };
}
