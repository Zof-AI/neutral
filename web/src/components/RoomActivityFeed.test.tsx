import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import { RoomActivityFeed } from "./RoomActivityFeed";

const changed = (id: string, ...paths: string[]) => ({
  id,
  at: 1_797_000_000,
  kind: "changed",
  person: "Theo Vale",
  agents: [{ key: "codex", name: "Codex", harness: "codex-native" }],
  files: paths.map((path) => ({ path, additions: 2, deletions: 1 })),
  more_files: 0,
});

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <RoomActivityFeed room="r1" active />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("says who changed which files and when, and loads older entries once each", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockImplementation(async (path) =>
      String(path).includes("after=")
        ? Response.json({ entries: [changed("e1", "a.ts"), changed("e0", "z.ts")], next: null })
        : Response.json({ entries: [changed("e1", "a.ts", "b.ts", "c.ts", "d.ts")], next: "e1" }),
    );
  show();
  await screen.findByText("Codex changed 4 files");
  expect(screen.getByText("Added by Theo Vale")).toBeInTheDocument();
  expect(screen.queryByText("d.ts")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show 1 more" }));
  expect(screen.getByText("d.ts")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Show older" }));
  await screen.findByText("z.ts");
  expect(screen.queryByRole("button", { name: "Show older" })).toBeNull();
  expect(screen.getAllByText(/^Codex changed/)).toHaveLength(2);
  expect(fetch.mock.calls.map(([path]) => String(path))).toEqual([
    "/v1/sessions/r1/activity",
    "/v1/sessions/r1/activity?after=e1",
  ]);
});

it("says when nothing has happened, and why activity couldn't be read", async () => {
  vi.spyOn(identity, "authenticatedFetch").mockImplementation(async () =>
    Response.json({ entries: [], next: null }),
  );
  show();
  await screen.findByText("Nothing yet. Changes, landings and hand-offs appear here.");
  cleanup();
  vi.spyOn(identity, "authenticatedFetch").mockImplementation(async () =>
    Response.json({ error: { code: "conflict", message: "Room is off." } }, { status: 409 }),
  );
  show();
  await waitFor(
    () =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Couldn't read the room's activity. Room is off.",
      ),
    { timeout: 4000 },
  );
});
