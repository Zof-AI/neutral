import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithQueryClient } from "@/test/renderWithQueryClient";
import { ZOF_TESTS, ZOF_TESTS_HIDDEN_STORAGE_KEY } from "@/lib/zofTests";
import { ZofTestsSection } from "./ZofTestsSection";

const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  authenticatedFetch: fetchMock,
}));

function answer(status: number, body: unknown) {
  fetchMock.mockResolvedValue(new Response(JSON.stringify(body), { status }));
}

beforeEach(() => {
  window.localStorage.clear();
  fetchMock.mockReset();
});
afterEach(cleanup);

const CONNECTED = {
  connected: true,
  state: "connected",
  company_name: "Example Co",
  console_origin: "https://console.example.test",
  reason: null,
};

const ROUTES: Record<string, string> = {
  "Test my checkout flow": "https://console.example.test/routines/new",
  "Test my Android app": "https://console.example.test/mobile-tests",
  "Try my app on a clean machine": "https://console.example.test/routines/new?target=desktop",
  "Find my security holes": "https://console.example.test/security/assessments/new",
  "Red-team my AI agent": "https://console.example.test/agent-testing/red-team/new",
  "Check this pull request": "https://console.example.test/run/new",
};

describe("ZofTestsSection", () => {
  it("shows six tests and the connect bar when not connected", async () => {
    answer(200, { connected: false, state: "not_connected", reason: "workspace_not_bound" });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(screen.getByRole("heading", { name: "See what Zof can test" })).toBeTruthy();
    expect(
      await screen.findByText(
        "Free to try. Bring your own model if you like. Neutral keeps working without Zof.",
      ),
    ).toBeTruthy();
    for (const title of Object.keys(ROUTES)) {
      expect(screen.getByRole("button", { name: new RegExp(title) }).textContent).toContain("Try");
    }
    expect(screen.getByRole("button", { name: "Connect to Zof" })).toBeTruthy();
    expect(screen.queryByText(/Open in Zof/)).toBeNull();
    expect(screen.queryByText("Open ↗")).toBeNull();
  });

  it("keeps each card's full description in its accessible name", async () => {
    answer(200, { connected: false, state: "not_connected" });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    await screen.findByRole("button", { name: new RegExp(ZOF_TESTS[0]!.title) });
    for (const test of ZOF_TESTS) {
      const card = screen.getByRole("button", { name: new RegExp(test.title) });
      expect(card.textContent).toContain(test.description);
      expect(screen.getByText(test.description).getAttribute("title")).toBe(test.description);
    }
  });

  it("keeps today's connect bar when Zof isn't set up on this server", async () => {
    answer(200, { connected: false, state: "not_configured", reason: "not_configured" });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(await screen.findByRole("button", { name: "Connect to Zof" })).toBeTruthy();
    expect(screen.getByText(/Connect your company’s Zof account to start\./)).toBeTruthy();
    expect(screen.queryByText(/Couldn’t reach Zof/)).toBeNull();
  });

  it("shows no connect bar and inert cards while the status is loading", () => {
    fetchMock.mockReturnValue(new Promise(() => {}));
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(screen.getByText("Test my checkout flow")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Connect to Zof" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Test my checkout flow/ })).toBeNull();
    expect(screen.queryByText("Try")).toBeNull();
  });

  describe("couldn't check", () => {
    function expectCouldntCheck() {
      expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Connect to Zof" })).toBeNull();
      expect(screen.queryByText(/Connect your company’s Zof account/)).toBeNull();
      expect(screen.queryByText("Try")).toBeNull();
      expect(screen.queryByText("Open ↗")).toBeNull();
      expect(screen.queryAllByRole("link")).toHaveLength(0);
      for (const title of Object.keys(ROUTES)) {
        expect(screen.queryByRole("button", { name: new RegExp(title) })).toBeNull();
      }
    }

    it.each([
      [
        "the server says so",
        () => answer(200, { connected: false, state: "couldnt_check", reason: "timeout" }),
      ],
      ["the server answers 503", () => answer(503, { error: "unavailable" })],
      ["the read fails", () => fetchMock.mockRejectedValue(new Error("offline"))],
      [
        "the body isn't JSON",
        () => fetchMock.mockResolvedValue(new Response("<html>", { status: 200 })),
      ],
      ["the state is unknown", () => answer(200, { connected: false, state: "maybe" })],
      [
        "state says connected but connected is false",
        () => answer(200, { connected: false, state: "connected" }),
      ],
      [
        "an older server names a rate limit",
        () => answer(200, { connected: false, reason: "rate_limited" }),
      ],
    ])("shows Couldn't reach Zof when %s, never the connect bar", async (_, serve) => {
      serve();
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      expect(
        await screen.findByText("Couldn’t reach Zof right now. Neutral keeps working without Zof."),
      ).toBeTruthy();
      expectCouldntCheck();
    });

    it("checks again on Retry and shows the answer", async () => {
      answer(200, { connected: false, state: "couldnt_check", reason: "unavailable" });
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      const retry = await screen.findByRole("button", { name: "Retry" });
      answer(200, CONNECTED);
      fireEvent.click(retry);
      expect(
        await screen.findByText("Connected to Example Co · usage comes from your Zof credits."),
      ).toBeTruthy();
      expect(screen.queryByText(/Couldn’t reach Zof/)).toBeNull();
      expect(screen.getAllByText("Open ↗")).toHaveLength(6);
    });

    it("waits until the server will ask Zof again, then lets Retry check", async () => {
      answer(200, {
        connected: false,
        state: "couldnt_check",
        reason: "rate_limited",
        retry_in: 1,
      });
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      expect(await screen.findByText(/You can retry at \d{1,2}:\d{2}:\d{2}/)).toBeTruthy();
      const retry = screen.getByRole<HTMLButtonElement>("button", { name: "Retry" });
      expect(retry.disabled).toBe(true);
      fireEvent.click(retry);
      expect(fetchMock).toHaveBeenCalledTimes(1);

      await waitFor(() => expect(retry.disabled).toBe(false), { timeout: 3000 });
      expect(screen.queryByText(/You can retry at/)).toBeNull();
      answer(200, CONNECTED);
      fireEvent.click(retry);
      expect(
        await screen.findByText("Connected to Example Co · usage comes from your Zof credits."),
      ).toBeTruthy();
    });

    it("lets Retry check at once when the server gives no wait", async () => {
      answer(200, { connected: false, state: "couldnt_check", reason: "timeout", retry_in: 0 });
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      const retry = await screen.findByRole<HTMLButtonElement>("button", { name: "Retry" });
      expect(retry.disabled).toBe(false);
      expect(screen.queryByText(/You can retry at/)).toBeNull();
    });
  });

  it("reads an older server's not-bound reason as not connected", async () => {
    answer(200, { connected: false, reason: "workspace_not_bound" });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(await screen.findByRole("button", { name: "Connect to Zof" })).toBeTruthy();
  });

  it.each([
    ["revoked", "Zof was disconnected from this workspace. Connect it again to start."],
    ["expired", "This workspace’s Zof connection expired. Connect it again to start."],
  ])("says the connection was %s and offers to connect again", async (state, copy) => {
    answer(200, { connected: false, state, reason: `credential_${state}` });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(await screen.findByText(copy)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Connect to Zof" })).toBeTruthy();
    expect(screen.queryByText(/Couldn’t reach Zof/)).toBeNull();
  });

  it("opens the Zof explainer from the connect button and from a card", async () => {
    answer(200, { connected: false, state: "not_connected" });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    fireEvent.click(await screen.findByRole("button", { name: "Connect to Zof" }));
    expect(screen.getByText("Add a third eye before you ship")).toBeTruthy();
    expect(screen.getByText(/Zof isn’t connected to this workspace yet\./)).toBeTruthy();
    expect(screen.queryByText(/in this room/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByText("Add a third eye before you ship")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Test my Android app/ }));
    expect(screen.getByText("Add a third eye before you ship")).toBeTruthy();
  });

  it("links each card to its Zof Console page when connected", async () => {
    answer(200, CONNECTED);
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(
      await screen.findByText("Connected to Example Co · usage comes from your Zof credits."),
    ).toBeTruthy();
    for (const [title, href] of Object.entries(ROUTES)) {
      const link = screen.getByRole("link", { name: new RegExp(title) });
      expect(link.getAttribute("href")).toBe(href);
      expect(link.getAttribute("target")).toBe("_blank");
      expect(link.getAttribute("rel")).toContain("noopener");
    }
    expect(screen.getAllByText("Open ↗")).toHaveLength(6);
    expect(screen.queryByText("Try")).toBeNull();
    expect(screen.queryByText(/Open in Zof/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect to Zof" })).toBeNull();
  });

  it("shows no links when connected without a console origin", async () => {
    answer(200, { ...CONNECTED, console_origin: null });
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    await screen.findByText(/Connected to Example Co/);
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    expect(screen.queryAllByRole("button", { name: /Test my checkout flow/ })).toHaveLength(0);
    expect(screen.queryByText("Open ↗")).toBeNull();
  });

  describe("availability badges", () => {
    const ALL_STATES = {
      tests: {
        website: { state: "ready", reason: null, link: "/routines/new" },
        mobile: { state: "needs_setup", reason: "no_app", link: "/mobile-tests/apps/new" },
        desktop: { state: "off", reason: "switch_off", link: "/settings/features#desktop" },
        security: { state: "coming_soon", reason: "staff_only", link: null },
        agent: { state: "paused", reason: "credits", link: "/settings/billing" },
        code: { state: "paused", reason: "overdue", link: "/settings/billing" },
      },
      expires_in: 60,
    };

    function serve(availability: unknown, status = 200) {
      fetchMock.mockImplementation(async (url: string) =>
        url === "/v1/zof/test-availability"
          ? new Response(JSON.stringify(availability), { status })
          : new Response(JSON.stringify(CONNECTED), { status: 200 }),
      );
    }

    function badgeOf(title: string): string | null {
      const link = screen.getByRole("link", { name: new RegExp(title) });
      return link.querySelector("[data-slot=card-badge]")?.textContent ?? null;
    }

    it("shows each state's copy beside Open ↗ and links to the console page it names", async () => {
      serve(ALL_STATES);
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      expect(await screen.findByText("Ready")).toBeTruthy();
      expect(badgeOf("Test my checkout flow")).toBe("Ready");
      expect(badgeOf("Test my Android app")).toBe("Set up first");
      expect(badgeOf("Try my app on a clean machine")).toBe("Not turned on");
      expect(badgeOf("Find my security holes")).toBe("Coming soon");
      expect(badgeOf("Red-team my AI agent")).toBe("Out of credits");
      expect(badgeOf("Check this pull request")).toBe("Payment overdue");
      expect(screen.getAllByText("Open ↗")).toHaveLength(6);
      const href = (title: string) =>
        screen.getByRole("link", { name: new RegExp(title) }).getAttribute("href");
      expect(href("Test my Android app")).toBe(
        "https://console.example.test/mobile-tests/apps/new",
      );
      expect(href("Try my app on a clean machine")).toBe(
        "https://console.example.test/settings/features#desktop",
      );
      expect(href("Find my security holes")).toBe(ROUTES["Find my security holes"]);
    });

    it("says Cap reached for a paused cap", async () => {
      serve({ tests: { code: { state: "paused", reason: "cap", link: null } }, expires_in: 60 });
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      expect(await screen.findByText("Cap reached")).toBeTruthy();
    });

    it("drops unknown states, unknown kinds and links that leave the console", async () => {
      serve({
        tests: {
          website: { state: "maybe", reason: null, link: "/routines/new" },
          mobile: { state: "ready", reason: null, link: "//evil.example.test/x" },
          quantum: { state: "ready", reason: null, link: "/q" },
          code: { state: "ready", reason: null, link: "/run/new" },
        },
        expires_in: 60,
      });
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      await screen.findByText("Ready");
      expect(badgeOf("Test my checkout flow")).toBeNull();
      expect(badgeOf("Test my Android app")).toBeNull();
      expect(screen.getByRole("link", { name: /Test my Android app/ }).getAttribute("href")).toBe(
        ROUTES["Test my Android app"],
      );
      expect(screen.getAllByText("Ready")).toHaveLength(1);
    });

    it("shows the 1a cards with no badges when the read fails", async () => {
      serve({ code: "unavailable" }, 503);
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      await screen.findByText(/Connected to Example Co/);
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith("/v1/zof/test-availability", expect.anything()),
      );
      expect(screen.getAllByText("Open ↗")).toHaveLength(6);
      expect(document.querySelector("[data-slot=card-badge]")).toBeNull();
    });

    it("never asks for badges when not connected", async () => {
      answer(200, { connected: false, state: "not_connected" });
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      await screen.findByRole("button", { name: "Connect to Zof" });
      expect(fetchMock.mock.calls.map(([url]) => url)).not.toContain("/v1/zof/test-availability");
      expect(document.querySelector("[data-slot=card-badge]")).toBeNull();
    });

    it("keeps badge and pill on one row of a 390 px card", async () => {
      serve(ALL_STATES);
      renderWithQueryClient(<ZofTestsSection placement="home" />);
      const badge = await screen.findByText("Payment overdue");
      const row = badge.parentElement!;
      expect(row.className).toContain("shrink-0");
      expect(badge.className).toContain("whitespace-nowrap");
      expect(row.querySelector("[data-slot=card-pill]")).not.toBeNull();
    });
  });

  it("remembers Hide on the home screen", async () => {
    answer(200, { connected: false });
    const { unmount } = renderWithQueryClient(<ZofTestsSection placement="home" />);
    fireEvent.click(screen.getByRole("button", { name: "Hide" }));
    expect(screen.queryByText("Test my checkout flow")).toBeNull();
    expect(window.localStorage.getItem(ZOF_TESTS_HIDDEN_STORAGE_KEY)).toBe("true");
    unmount();
    renderWithQueryClient(<ZofTestsSection placement="home" />);
    expect(screen.queryByText("Test my checkout flow")).toBeNull();
  });

  it("always shows on the Tests page and can bring it back to the home screen", async () => {
    window.localStorage.setItem(ZOF_TESTS_HIDDEN_STORAGE_KEY, "true");
    answer(200, { connected: false });
    renderWithQueryClient(<ZofTestsSection placement="page" />);
    expect(screen.getByText("Test my checkout flow")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Hide" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show on home" }));
    await waitFor(() =>
      expect(window.localStorage.getItem(ZOF_TESTS_HIDDEN_STORAGE_KEY)).toBeNull(),
    );
  });
});
