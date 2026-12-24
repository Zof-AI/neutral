// What the sidebar's file and pull request tabs show, loaded with the first one opened.
import { latePart } from "@/components/latePart";
import { cn } from "@/lib/utils";

import { WORKSPACE_SIDEBAR_LAYOUT, WORKSPACE_TOOLBAR_CLASS } from "../WorkspaceSidebarLayout";

export const FilesPageViewer = latePart(
  () => import("./FilesPageViewer").then((m) => m.FilesPageViewer),
  {
    name: "the file viewer",
    // The page's own toolbar and grid, so the tree beside it stays put and can be toggled.
    frame: (content, { path, toolbarTrailing }) => (
      <div
        data-testid="file-page-loading"
        className={cn("flex min-h-0 flex-col bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)}
      >
        <div className={cn(WORKSPACE_TOOLBAR_CLASS, WORKSPACE_SIDEBAR_LAYOUT.toolbar)}>
          <span className="min-w-0 flex-1 truncate">{path}</span>
          {toolbarTrailing}
        </div>
        <div className={cn("flex min-h-0 flex-1 flex-col", WORKSPACE_SIDEBAR_LAYOUT.content)}>
          {content}
        </div>
      </div>
    ),
  },
);

export const PullRequestPageBody = latePart(
  () => import("@/pullRequestPage/PullRequestPageBody").then((m) => m.PullRequestPageBody),
  { name: "the pull request" },
);
