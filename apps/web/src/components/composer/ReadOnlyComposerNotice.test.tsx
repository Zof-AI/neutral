import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ReadOnlyComposerNotice } from "./ReadOnlyComposerNotice";
import { authenticatedFetch } from "@/lib/identity";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const REQUEST_URL = "/v1/sessions/s1/edit-access-request";
const withInbox = { inbox_items_available: true } as ServerInfo;
const withoutInbox = { inbox_items_available: false } as ServerInfo;

let pending: boolean;
let posts: number;

beforeEach(() => {
  vi.resetAllMocks();
  pending = false;
  posts = 0;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) !== REQUEST_URL) return new Response(null, { status: 404 });
    if (init?.method === "POST") {
      posts += 1;
      const duplicate = pending;
      pending = true;
      return new Response(JSON.stringify({ pending: true, duplicate }));
    }
    return new Response(JSON.stringify({ pending }));
  });
});

function renderNotice(info: ServerInfo = withInbox, sessionId: string | null = "s1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <CapabilitiesContext.Provider value={info}>
      <QueryClientProvider client={client}>
        <ReadOnlyComposerNotice sessionId={sessionId} />
      </QueryClientProvider>
    </CapabilitiesContext.Provider>,
  );
}

describe("ReadOnlyComposerNotice", () => {
  it("says the session is view only and asks the owner once", async () => {
    renderNotice();

    expect(screen.getByText("View only. Ask the owner for edit access.")).toBeInTheDocument();
    const button = await screen.findByRole("button", { name: "Ask for edit access" });
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.click(button);

    const sent = await screen.findByRole("button", { name: "Request sent" });
    expect(sent).toBeDisabled();
    expect(posts).toBe(1);
  });

  it("shows a request already sent after a reload", async () => {
    pending = true;
    renderNotice();

    expect(await screen.findByRole("button", { name: "Request sent" })).toBeDisabled();
    expect(posts).toBe(0);
  });

  it("says what failed and lets the viewer try again", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async (_input, init) =>
      init?.method === "POST"
        ? new Response(JSON.stringify({ error: { code: "internal", message: "boom" } }), {
            status: 500,
          })
        : new Response(JSON.stringify({ pending: false })),
    );
    renderNotice();

    const button = await screen.findByRole("button", { name: "Ask for edit access" });
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.click(button);

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't send the request.");
    expect(screen.getByRole("button", { name: "Ask for edit access" })).toBeEnabled();
  });

  it("offers no request without an Inbox or a session", async () => {
    renderNotice(withoutInbox);
    expect(screen.getByText("View only. Ask the owner for edit access.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();

    renderNotice(withInbox, null);
    await waitFor(() => expect(authenticatedFetch).not.toHaveBeenCalled());
    expect(screen.queryByRole("button")).toBeNull();
  });
});
