import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  commit: "a".repeat(40),
  can_undo: key === "codex",
  undo_blocked: key === "codex" ? null : "Only the person who added this agent can undo its work.",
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

let membersAgents: unknown[] = [];
let undoAnswer = () => Response.json({ undone: ["pay.ts"] });

function serve(body: unknown, status = 200) {
  return vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path) => {
    const url = String(path);
    if (url.endsWith("/members")) return Response.json({ people: [], agents: membersAgents });
    if (url.endsWith("/undo")) return undoAnswer();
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

async function pick(name: string) {
  fireEvent.keyDown(await screen.findByRole("combobox", { name: "Show changes by" }), {
    key: "ArrowDown",
  });
  fireEvent.keyDown(screen.getByRole("option", { name }), { key: "Enter" });
}

afterEach(() => {
  cleanup();
  membersAgents = [];
  undoAnswer = () => Response.json({ undone: ["pay.ts"] });
  vi.restoreAllMocks();
});

describe("RoomChangesReview", () => {
  it("names the agent on every file, and who else changed it", async () => {
    serve(listing);
    show();
    await screen.findByTestId("room-changes-review");
    expect(files()).toEqual(["pay.ts modified Claude, also Codex", "logo.png modified Codex"]);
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
      expect(files()).toEqual(["pay.ts modified Codex, also Claude", "logo.png modified Codex"]),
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

describe("undoing an agent's work", () => {
  it("says exactly what goes back, then sends the work that was shown", async () => {
    const fetch = serve({
      ...listing,
      files: [
        { path: "pay.ts", authors: [row("codex")] },
        { path: "new.ts", authors: [{ ...row("codex"), change: "added" }] },
        { path: "old.ts", authors: [{ ...row("codex"), change: "deleted" }] },
        { path: "theirs.ts", authors: [row("claude")] },
      ],
    });
    show();
    await pick("Codex");
    fireEvent.click(await screen.findByRole("button", { name: "Undo all of Codex's changes" }));
    const dialog = screen.getByRole("dialog", { name: "Undo Codex's changes to 3 files?" });
    expect(
      within(dialog)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["pay.ts goes back to before its changes", "new.ts is removed", "old.ts comes back"]);
    expect(fetch.mock.calls.some(([path]) => String(path).endsWith("/undo"))).toBe(false);

    fireEvent.click(within(dialog).getByRole("button", { name: "Undo 3 files" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(fetch).toHaveBeenCalledWith("/v1/sessions/r1/agents/codex/undo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ commit: "a".repeat(40), paths: ["pay.ts", "new.ts", "old.ts"] }),
    });
  });

  it("keeps the dialog open with the reason when the server refuses", async () => {
    undoAnswer = () =>
      Response.json(
        { error: { code: "conflict", message: "This agent's files changed since you looked." } },
        { status: 409 },
      );
    serve(listing);
    show();
    await pick("Codex");
    fireEvent.click(await screen.findByRole("button", { name: "Undo all of Codex's changes" }));
    fireEvent.click(screen.getByRole("button", { name: "Undo 2 files" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("changed since you looked");
  });

  it("is disabled with the server's reason where the viewer may not undo", async () => {
    serve(listing);
    show();
    await pick("Claude Code");
    await waitFor(() => expect(files()).toHaveLength(1));
    const all = await screen.findByRole("button", { name: "Undo all of Claude Code's changes" });
    expect(all).toBeDisabled();
    expect(
      screen.getByText("Only the person who added this agent can undo its work."),
    ).toBeInTheDocument();
    const file = (path: string) => captured.review!.files.find((listed) => listed.path === path)!;
    expect(captured.review!.fileActions!(file("pay.ts"))).toMatchObject([
      { id: "undo", disabledReason: "Only the person who added this agent can undo its work." },
    ]);

    await pick("Codex");
    await waitFor(() => expect(files()).toHaveLength(2));
    const [undo] = captured.review!.fileActions!(file("pay.ts"));
    act(() => undo!.run());
    expect(
      screen.getByRole("dialog", { name: "Undo Codex's changes to 1 file?" }),
    ).toBeInTheDocument();
  });

  it("waits for the agent's turn to end", async () => {
    membersAgents = [
      { key: "codex", name: "Codex", harness: "codex-native", status: "working", default: false },
    ];
    serve(listing);
    show();
    await pick("Codex");
    const undo = await screen.findByRole("button", { name: "Undo all of Codex's changes" });
    await waitFor(() => expect(undo).toBeDisabled());
    expect(screen.getByText("Undo when Codex's turn ends")).toBeInTheDocument();
  });
});
