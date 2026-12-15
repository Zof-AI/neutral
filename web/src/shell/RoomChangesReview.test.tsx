import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { DiffReview } from "@/components/diff-review/DiffReview";
import * as identity from "@/lib/identity";
import { RoomChangesReview } from "./RoomChangesReview";

const captured = vi.hoisted(() => ({ review: null as ComponentProps<typeof DiffReview> | null }));
vi.mock("@/components/diff-review/DiffReview", () => ({
  DiffReview: (props: ComponentProps<typeof DiffReview>) => {
    captured.review = props;
    return (
      <ul>
        {props.files.map((file) => (
          <li key={file.path} data-testid="file">
            {`${file.path} ${file.change} ${file.notes?.join(" | ")}`}
          </li>
        ))}
      </ul>
    );
  },
}));

const author = (key: string, name: string, person: string) => ({
  key,
  name,
  harness: `${key}-native`,
  added_by: person.toLowerCase(),
  added_by_name: person,
  files: 1,
  more: 0,
});
const row = (key: string, additions: number | null = 1) => ({
  key,
  change: "modified",
  additions,
  deletions: additions === null ? null : 0,
  version: `${key}-1`,
});
const listing = {
  authors: [author("claude", "Claude Code", "Leila"), author("codex", "Codex", "Theo")],
  files: [
    { path: "pay.ts", authors: [row("claude"), row("codex")] },
    { path: "logo.png", authors: [row("codex", null)] },
  ],
  unavailable: [] as unknown[],
  as_of: new Date().toISOString(),
};

function serve(body: unknown, status = 200) {
  return vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) => {
    const url = String(path);
    if (url.endsWith("/members")) return Response.json({ people: [], agents: [] });
    if (url.includes("/changes/file"))
      return Response.json({ before: { text: "one\n" }, after: { text: "two\n" } });
    return Response.json(body, { status });
  });
}

function show(props: Partial<ComponentProps<typeof RoomChangesReview>> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const toolbar = document.body.appendChild(document.createElement("div"));
  onTestFinished(() => toolbar.remove());
  return render(
    <QueryClientProvider client={client}>
      <RoomChangesReview room="r1" active toolbar={toolbar} {...props} />
    </QueryClientProvider>,
  );
}

const files = () => screen.getAllByTestId("file").map((file) => file.textContent);

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("RoomChangesReview", () => {
  it("names the agent and its person on every file, and who else changed it", async () => {
    serve(listing);
    show();
    await screen.findByTestId("room-changes-review");
    expect(files()).toEqual([
      "pay.ts modified Claude Code, added by Leila | Also changed by Codex",
      "logo.png modified Codex, added by Theo",
    ]);
  });

  it("filters by an agent and loads that agent's version", async () => {
    const fetch = serve(listing);
    show();
    const filter = await screen.findByRole("combobox", { name: "Show changes by" });
    fireEvent.keyDown(filter, { key: "ArrowDown" });
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
      "Everyone",
      "Claude Code",
      "Codex",
      expect.stringContaining("Leila"),
      expect.stringContaining("Theo"),
    ]);
    fireEvent.keyDown(screen.getByRole("option", { name: "Codex" }), { key: "Enter" });
    await waitFor(() =>
      expect(files()).toEqual([
        "pay.ts modified Codex, added by Theo | Also changed by Claude Code",
        "logo.png modified Codex, added by Theo",
      ]),
    );
    expect(screen.getByText("2 files")).toBeInTheDocument();
    await waitFor(() =>
      expect(fetch.mock.calls.map(([path]) => String(path))).toContain(
        "/v1/sessions/r1/changes/file?path=pay.ts&author=codex",
      ),
    );
    // A binary file has no text to ask for.
    expect(fetch.mock.calls.some(([path]) => String(path).includes("logo.png"))).toBe(false);
  });

  it("says which agents couldn't be read and that an old read is old", async () => {
    serve({
      ...listing,
      unavailable: [{ key: "cursor", name: "Cursor", reason: "The computer isn't connected." }],
      as_of: "2020-01-01T10:00:00Z",
    });
    show();
    const notes = await screen.findByTestId("room-changes-notes");
    expect(notes).toHaveTextContent("Cursor: The computer isn't connected.");
    expect(notes).toHaveTextContent(/As of /);
  });

  it("shows why the changes couldn't be read, with a way to try again", async () => {
    const fetch = serve({ error: { code: "conflict", message: "Room is off." } }, 409);
    show();
    expect(await screen.findByRole("alert", {}, { timeout: 4000 })).toHaveTextContent(
      "Couldn't read the agents' changes. Room is off.",
    );
    serve(listing);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByTestId("room-changes-review");
    expect(fetch).toHaveBeenCalled();
  });

  it("reads nothing while its tab is hidden", () => {
    const fetch = serve(listing);
    show({ active: false });
    expect(fetch.mock.calls.some(([path]) => String(path).includes("/changes"))).toBe(false);
  });
});
