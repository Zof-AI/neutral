// The diff drawn on the page itself when its workers can't: plain text in two themes kept here,
// so a page left open across an update needs no file the server no longer has.

import { preloadHighlighter, registerCustomTheme } from "@pierre/diffs";

export const PLAIN_DIFF_THEME = {
  light: "neutral-plain-light",
  dark: "neutral-plain-dark",
} as const;

// GitHub's own backgrounds and change colours, as the highlighted diff uses.
const COLORS = {
  light: {
    text: "#24292e",
    page: "#ffffff",
    added: "#28a745",
    deleted: "#d73a49",
    changed: "#005cc5",
  },
  dark: {
    text: "#e1e4e8",
    page: "#24292e",
    added: "#34d058",
    deleted: "#ea4a5a",
    changed: "#79b8ff",
  },
};

let registered = false;

function register(): void {
  if (registered) return;
  registered = true;
  for (const mode of ["light", "dark"] as const) {
    const { text, page, added, deleted, changed } = COLORS[mode];
    const name = PLAIN_DIFF_THEME[mode];
    registerCustomTheme(name, () =>
      Promise.resolve({
        name,
        type: mode,
        fg: text,
        bg: page,
        colors: {
          "editor.foreground": text,
          "editor.background": page,
          "gitDecoration.addedResourceForeground": added,
          "gitDecoration.deletedResourceForeground": deleted,
          "gitDecoration.modifiedResourceForeground": changed,
        },
        settings: [{ settings: { foreground: text, background: page } }],
      }),
    );
  }
}

/** Get the page ready to draw plain diffs; rejects when even that can't start. */
export async function loadPlainDiffs(): Promise<void> {
  register();
  await preloadHighlighter({ themes: Object.values(PLAIN_DIFF_THEME), langs: ["text"] });
}
