import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderMentionTokens } from "./MentionTokenOverlay";

describe("renderMentionTokens", () => {
  it("paints an attached session's @ as a history icon in the same slot, keeping the text aligned", () => {
    render(
      <div data-testid="mirror">
        {renderMentionTokens(
          "see @Codex room and @src/a.ts",
          ["@Codex room", "@src/a.ts"],
          ["@Codex room"],
        )}
      </div>,
    );
    // The mirror sits under the textarea, so its text must match the draft glyph for glyph.
    expect(screen.getByTestId("mirror").textContent).toBe("see @Codex room and @src/a.ts");
    const [session, file] = screen.getAllByTestId("composer-mention-token");
    expect(session).toHaveAttribute("data-mention-kind", "session-history");
    expect(session!.querySelector("svg")).not.toBeNull();
    const at = session!.querySelector("[data-mention-at]");
    expect(at).toHaveTextContent("@");
    expect(at).toHaveClass("invisible");
    expect(file).not.toHaveAttribute("data-mention-kind");
    expect(file!.querySelector("svg")).toBeNull();
  });
});
