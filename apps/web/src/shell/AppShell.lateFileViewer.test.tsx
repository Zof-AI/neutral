// A file link opens the viewer, which loads after the app: what shows until it does.
import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type * as UseSessionModule from "@/hooks/useSession";
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as UsePullRequestsModule from "@/hooks/usePullRequests";
import type * as UseIsMobileViewportModule from "@/hooks/useIsMobileViewport";
import type * as FilesPanelModule from "./FilesPanel";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { writeWorkspacePanelDefault } from "@/lib/workspacePanelPreferences";

const viewport = vi.hoisted(() => ({ mobile: false }));
const viewerChunk = vi.hoisted(() => ({ missing: false }));

vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useConversations: vi.fn(),
  useStopSession: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  // Keep the real module (inventoryTerminals etc.) — only the
  // network-backed hook is replaced.
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: vi.fn(() => ({ terminals: [], isLoading: false, error: null })),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceChangedFilesModule>()),
  useWorkspaceEnvironment: vi.fn(() => ({
    data: { available: true, root: null },
    isLoading: false,
  })),
  useWorkspaceChangedFiles: vi.fn(() => ({
    data: { data: [] },
    isSuccess: true,
    isLoading: false,
  })),
}));
vi.mock("@/hooks/usePullRequests", async (importOriginal) => ({
  // Keep the real module (types, the panel's sibling hooks) — only the
  // info hook AppShell reads is replaced, per-test below.
  ...(await importOriginal<typeof UsePullRequestsModule>()),
  usePullRequestInfo: vi.fn(() => ({ data: undefined, isLoading: true })),
}));
vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: vi.fn(() => ({ children: [], isLoading: false, error: null })),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionModule>()),
  useSession: vi.fn(() => ({ session: null, isLoading: false, error: null })),
}));
vi.mock("@/hooks/useAgents", () => ({
  useSessionAgent: vi.fn(() => ({ data: undefined })),
  useCreateMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useUpdateMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useDeleteMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
}));
vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => ({
  ...(await importOriginal<typeof UseIsMobileViewportModule>()),
  useIsMobileViewport: () => viewport.mobile,
}));
vi.mock("./Sidebar", () => ({
  Sidebar: () => <div data-testid="sidebar" />,
  isMobileViewport: () => viewport.mobile,
}));
vi.mock("./FilesPanel", async (importOriginal) => ({
  ...(await importOriginal<typeof FilesPanelModule>()),
  FilesPanel: () => <div data-testid="files-panel" />,
}));
vi.mock("./FileViewer", () => ({
  // Read when the late viewer's import settles, so a test can fail that load.
  get FileViewer() {
    if (viewerChunk.missing) {
      throw new TypeError("Failed to fetch dynamically imported module: /assets/FileViewer.js");
    }
    return ({ path }: { path: string }) => <div data-testid="file-viewer">{path}</div>;
  },
}));

import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { useConversations } from "@/hooks/useConversations";
import { AppShell } from "./AppShell";

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  writeWorkspacePanelDefault("open");
  viewport.mobile = false;
  viewerChunk.missing = false;
  vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.mocked(useConversations).mockReturnValue({
    data: {
      pages: [
        {
          data: [
            {
              id: "conv_ws",
              object: "conversation" as const,
              title: null,
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: null,
              host_id: null,
              runner_id: null,
            },
          ],
          first_id: null,
          last_id: null,
          has_more: false,
        },
      ],
      pageParams: [undefined],
    },
  } as never);
});

function LocationProbe() {
  return <output data-testid="search">{useLocation().search}</output>;
}

function renderShell(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SidebarDataProvider>
        <TooltipProvider>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="c/:conversationId" element={<LocationProbe />} />
              </Route>
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>,
  );
}

// Loaded, the viewer stays loaded, so the test that fails to load it comes first.
it("keeps the page usable when a linked file's viewer can't load on a phone", async () => {
  viewport.mobile = true;
  viewerChunk.missing = true;
  renderShell("/c/conv_ws?file=src/app.ts");

  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the file viewer.");
  expect(screen.getByTestId("file-viewer-loading")).toHaveTextContent("src/app.ts");
  expect(screen.getByRole("button", { name: "Refresh page" })).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Close file viewer" }));
  await waitFor(() => expect(screen.queryByTestId("file-viewer-loading")).toBeNull());
  expect(screen.getByTestId("search")).not.toHaveTextContent("file=");
});

it("opens a linked file once its viewer loads", async () => {
  viewerChunk.missing = true;
  renderShell("/c/conv_ws?file=src/app.ts");

  await screen.findByRole("alert");
  viewerChunk.missing = false;
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));

  expect(await screen.findByTestId("file-viewer")).toHaveTextContent("src/app.ts");
  expect(screen.queryByTestId("file-viewer-loading")).toBeNull();
  expect(screen.getByTestId("search")).toHaveTextContent("file=");
});
