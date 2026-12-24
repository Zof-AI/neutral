// @vitest-environment node
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";

import { expect, it } from "vitest";

const SRC = __dirname;

/** What the first screen never needs; each loads on demand through `import()`. */
const LATE_MODULES = [
  "shell/FileViewer.tsx",
  "shell/PullRequestPanel.tsx",
  "newPullRequestPage/shell/PullRequestPanel.tsx",
  "pullRequestPage/PullRequestPageBody.tsx",
  "shell/workspaceTabs/placeViews/FilesPageViewer.tsx",
  "spaces/ui/SpaceView.tsx",
  "spaces/ui/SpaceTemplateGallery.tsx",
  "spaces/templates/spaceTemplates.ts",
  "components/workflows/WorkflowStepsGraph.tsx",
];
const LATE_PACKAGES =
  /^(?:@tiptap\/|@pierre\/diffs|shiki$|shiki\/|@shikijs\/|mermaid$|@streamdown\/mermaid|@xyflow\/|@xterm\/|@codemirror\/|monaco-editor|remark-emoji|emojilib)/;

// Prettier starts every import at the line's start. `import { type X }` still loads its module.
const STATIC_IMPORT =
  /^(?:import|export)\s+(?!type\b)(?:(?:[\w*{][^;"'`]*?)\bfrom\s+)?["']([^"']+)["']/gm;

function resolveModule(specifier: string, from: string): string | undefined {
  const base = specifier.startsWith("@/")
    ? resolve(SRC, specifier.slice(2))
    : resolve(dirname(from), specifier);
  return [base, `${base}.ts`, `${base}.tsx`, `${base}/index.ts`, `${base}/index.tsx`].find(
    (path) => /\.tsx?$/.test(path) && existsSync(path) && statSync(path).isFile(),
  );
}

/** Every module and package that loads with `entry`, each with the import chain to it. */
function firstLoad(entry: string): Map<string, string[]> {
  const chains = new Map([[entry, [relative(SRC, entry)]]]);
  const queue = [entry];
  for (let file = queue.pop(); file !== undefined; file = queue.pop()) {
    const chain = chains.get(file)!;
    for (const [, specifier] of readFileSync(file, "utf8").matchAll(STATIC_IMPORT)) {
      const local = /^(?:\.|@\/)/.test(specifier);
      const target = local ? resolveModule(specifier, file) : specifier;
      if (target === undefined || chains.has(target)) continue;
      chains.set(target, [...chain, local ? relative(SRC, target) : target]);
      if (local) queue.push(target);
    }
  }
  return chains;
}

const loaded = firstLoad(resolve(SRC, "main.tsx"));
// The tabs sidebar has its own chunk, but opens beside most chats.
const sidebar = firstLoad(resolve(SRC, "shell/workspaceTabs/WorkspaceTabsHost.tsx"));

it("follows the app's static imports", () => {
  for (const module of ["App.tsx", "shell/AppShell.tsx", "shell/WorkspacePanel.tsx"]) {
    expect(loaded.has(resolve(SRC, module)), module).toBe(true);
  }
  expect(loaded.has("react")).toBe(true);
  expect(sidebar.has(resolve(SRC, "shell/workspaceTabs/placeViews/WorkspacePlaceView.tsx"))).toBe(
    true,
  );
});

it.each(LATE_MODULES)("loads %s only on demand", (module) => {
  // A moved file would pass unseen.
  expect(existsSync(resolve(SRC, module))).toBe(true);
  expect(loaded.get(resolve(SRC, module))).toBeUndefined();
  expect(sidebar.get(resolve(SRC, module))).toBeUndefined();
});

it("loads the editor, diff, diagram, terminal and highlighting libraries only on demand", () => {
  const early = [...loaded, ...sidebar].filter(([target]) => LATE_PACKAGES.test(target));
  expect(early.map(([, chain]) => chain.join(" > "))).toEqual([]);
});
