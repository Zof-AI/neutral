import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import { bringInPickFrom, type BringInPick } from "@/lib/roomMembers";
import { RoomBringInDialog } from "./RoomBringInDialog";

const ROOM = "conv_room";
const PREVIEW = `/v1/sessions/${ROOM}/bring-in/preview`;
const START = `/v1/sessions/${ROOM}/bring-in`;
const pick: BringInPick = { hostId: "host_mine", source: "codex", sessionId: "c-1" };

const draft = (extra: Record<string, unknown> = {}) => ({
  brief: "Brought-in work\nCarry on with the retry change.",
  chars: 48,
  tokens: 12,
  workspace: "/work/shop",
  same_repo: true,
  brief_only_reason: null,
  withheld: [".env", "deploy/server.pem"],
  tree: "f".repeat(40),
  files: [{ path: "api/retry.py", added: 12, removed: 3 }],
  ...extra,
});

function serve(previews: Record<string, unknown>[], starts: Response[]) {
  const sent: { path: string; body: Record<string, unknown> }[] = [];
  const spy = vi.spyOn(identity, "authenticatedFetch").mockImplementation(async (path, init) => {
    const url = String(path);
    sent.push({ path: url, body: JSON.parse(String(init?.body ?? "{}")) });
    if (url === PREVIEW) return Response.json(previews.shift() ?? draft());
    if (url === START) return starts.shift() ?? Response.json({}, { status: 201 });
    return new Response(null, { status: 404 });
  });
  return { sent, spy };
}

function renderDialog(briefOnly = false) {
  const onClose = vi.fn();
  const onStarted = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <RoomBringInDialog
        sessionId={ROOM}
        pick={pick}
        briefOnly={briefOnly}
        onClose={onClose}
        onStarted={onStarted}
      />
    </QueryClientProvider>,
  );
  return { onClose, onStarted };
}

const start = () => screen.getByRole("button", { name: "Start" });

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("bringInPickFrom", () => {
  it("reads the session the command line named, and nothing else", () => {
    expect(bringInPickFrom(new URLSearchParams("bring=codex&session=c-1&host=host_mine"))).toEqual(
      pick,
    );
    expect(bringInPickFrom(new URLSearchParams("bring=other&session=c-1&host=h"))).toBeNull();
    expect(bringInPickFrom(new URLSearchParams("bring=codex&host=h"))).toBeNull();
  });
});

describe("RoomBringInDialog", () => {
  it("shows the brief, the files and what stays behind, and starts only on Start", async () => {
    const { sent } = serve([draft()], []);
    const { onClose, onStarted } = renderDialog();

    expect(
      await screen.findByRole("textbox", { name: "Brief for the new agent" }),
    ).toHaveDisplayValue(/Carry on with the retry change/);
    expect(screen.getByText("api/retry.py")).toBeInTheDocument();
    expect(screen.getByText("Left out (looks like secrets)")).toBeInTheDocument();
    expect(screen.getByText(".env")).toBeInTheDocument();
    expect(sent.map((call) => call.path)).toEqual([PREVIEW]);

    fireEvent.click(start());

    await waitFor(() => expect(onStarted).toHaveBeenCalled());
    expect(onClose).toHaveBeenCalled();
    expect(sent[1]).toEqual({
      path: START,
      body: {
        host_id: "host_mine",
        source: "codex",
        session_id: "c-1",
        harness: "codex-native",
        brief: "Brought-in work\nCarry on with the retry change.",
        tree: "f".repeat(40),
        brief_only: false,
      },
    });
  });

  it("shows the new listing when the folder changed, and starts with what it now holds", async () => {
    const changed = Response.json(
      {
        error: {
          code: "folder_changed",
          message: "The folder changed since you reviewed it. Review it again, then press Start.",
        },
      },
      { status: 409 },
    );
    const later = draft({
      tree: "e".repeat(40),
      files: [{ path: "api/backoff.py", added: 4, removed: 0 }],
    });
    const { sent } = serve([draft(), later], [changed]);
    const { onStarted } = renderDialog();
    await screen.findByText("api/retry.py");

    fireEvent.click(start());

    expect(await screen.findByText("api/backoff.py")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "The folder changed since you reviewed it",
    );
    expect(onStarted).not.toHaveBeenCalled();

    fireEvent.click(start());

    await waitFor(() => expect(onStarted).toHaveBeenCalled());
    const starts = sent.filter((call) => call.path === START).map((call) => call.body.tree);
    expect(starts).toEqual(["f".repeat(40), "e".repeat(40)]);
  });

  it("sends only the brief when the folder can't come in", async () => {
    const reason =
      "This session's folder isn't in the room's repository. Send the brief alone instead?";
    const { sent } = serve(
      [draft({ same_repo: false, brief_only_reason: reason, tree: null, files: [], withheld: [] })],
      [],
    );
    const { onStarted } = renderDialog();

    expect(await screen.findByText(reason)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Send the brief" }));

    await waitFor(() => expect(onStarted).toHaveBeenCalled());
    expect(sent[1]?.body).toMatchObject({ brief_only: true, tree: null });
  });

  it("asks for a brief that lists no files when the command asked for the brief alone", async () => {
    const { sent } = serve([draft({ same_repo: false, tree: null, files: [], withheld: [] })], []);
    const { onStarted } = renderDialog(true);
    await screen.findByRole("textbox", { name: "Brief for the new agent" });

    fireEvent.click(screen.getByRole("button", { name: "Send the brief" }));

    await waitFor(() => expect(onStarted).toHaveBeenCalled());
    expect(sent[0]).toEqual({
      path: PREVIEW,
      body: { host_id: "host_mine", source: "codex", session_id: "c-1", brief_only: true },
    });
    expect(sent[1]?.body).toMatchObject({ brief_only: true, tree: null });
  });

  it("shows the server's refusal and starts nothing", async () => {
    serve(
      [],
      [
        Response.json(
          { error: { code: "not_found", message: "That computer isn't one of yours." } },
          { status: 404 },
        ),
      ],
    );
    const { onStarted, onClose } = renderDialog();
    await screen.findByText("api/retry.py");

    fireEvent.click(start());

    expect(await screen.findByRole("alert")).toHaveTextContent("That computer isn't one of yours.");
    expect(onStarted).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
});
