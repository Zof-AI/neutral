import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServerInfo } from "@/lib/capabilities";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { renderWithQueryClient } from "@/test/renderWithQueryClient";
import { ZOF_TESTS, ZOF_TESTS_HIDDEN_STORAGE_KEY } from "@/lib/zofTests";
import { ZofTestsSection } from "./ZofTestsSection";

const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  authenticatedFetch: fetchMock,
}));

/** Every read gets *body*; the connect routes answer as the server does with nothing pending. */
function answer(status: number, body: unknown) {
  fetchMock.mockImplementation(async (url: string) =>
    url === "/v1/zof/connect"
      ? new Response(JSON.stringify({ pending: false }), { status: 200 })
      : new Response(JSON.stringify(body), { status }),
  );
}

function serverInfo(connections: string[]): ServerInfo {
  return { enabled_connections: connections } as unknown as ServerInfo;
}

/** The section on a server that offers Zof sign-in, or on a self-hosted one that has no Zof yet. */
function renderSection(placement: "home" | "page" = "home", connections = ["zof"]) {
  const info = serverInfo(connections);
  return renderWithQueryClient(
    <MemoryRouter>
      <CapabilitiesContext.Provider value={info}>
        <ZofTestsSection placement={placement} />
      </CapabilitiesContext.Provider>
    </MemoryRouter>,
  );
}

/** Opens a card's "Learn more" and returns the dialog. */
function learnMore(title: string): HTMLElement {
  fireEvent.click(screen.getByRole("button", { name: new RegExp(title) }));
  return screen.getByRole("dialog", { name: title });
}

/** Where a card's dialog sends a connected person. */
function consoleHref(title: string): string | null {
  const dialog = learnMore(title);
  const link = within(dialog).getByRole("link", { name: "Open the Zof console" });
  expect(link.getAttribute("target")).toBe("_blank");
  expect(link.getAttribute("rel")).toContain("noopener");
  fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  return link.getAttribute("href");
}

const { openConsole } = vi.hoisted(() => ({ openConsole: vi.fn() }));
vi.mock("@/lib/zofTests", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  openZofConsole: openConsole,
}));

// The role comes from /v1/me, which these tests don't serve.
const admin = vi.hoisted(() => ({ value: true as boolean | null }));
vi.mock("@/hooks/useZofThirdEyeVariant", () => ({ useThirdEyeAdmin: () => admin.value }));

beforeEach(() => {
  admin.value = true;
  window.localStorage.clear();
  fetchMock.mockReset();
  openConsole.mockReset();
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
    renderSection();
    expect(await screen.findByRole("heading", { name: "See what Zof can test" })).toBeTruthy();
    expect(
      await screen.findByText(
        "Free to try. Bring your own model if you like. Neutral keeps working without Zof.",
      ),
    ).toBeTruthy();
    for (const title of Object.keys(ROUTES)) {
      expect(screen.getByRole("button", { name: new RegExp(title) }).textContent).toContain(
        "Learn more",
      );
    }
    expect(screen.getByRole("button", { name: "Connect to Zof" })).toBeTruthy();
  });

  it("keeps each card's full description in its accessible name", async () => {
    answer(200, { connected: false, state: "not_connected" });
    renderSection();
    await screen.findByRole("button", { name: new RegExp(ZOF_TESTS[0]!.title) });
    for (const test of ZOF_TESTS) {
      const card = screen.getByRole("button", { name: new RegExp(test.title) });
      expect(card.textContent).toContain(test.description);
      expect(screen.getByText(test.description).getAttribute("title")).toBe(test.description);
    }
  });

  it("keeps today's connect bar when Zof isn't set up on this server", async () => {
    answer(200, { connected: false, state: "not_configured", reason: "not_configured" });
    renderSection("page");
    expect(await screen.findByRole("link", { name: "Connect Zof" })).toBeTruthy();
    expect(screen.getByText(/Connect your company’s Zof account to use it\./)).toBeTruthy();
    expect(screen.queryByText(/Couldn’t reach Zof/)).toBeNull();
  });

  it("explains a test but offers no next step while the status is loading", () => {
    fetchMock.mockReturnValue(new Promise(() => {}));
    renderSection("page");
    expect(screen.getByText("Test my checkout flow")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Connect Zof" })).toBeNull();
    const dialog = learnMore("Test my checkout flow");
    expect(within(dialog).queryByRole("link")).toBeNull();
  });

  describe("couldn't check", () => {
    function expectCouldntCheck() {
      expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
      expect(screen.queryByRole("link", { name: "Connect Zof" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Connect to Zof" })).toBeNull();
      expect(screen.queryByText(/Connect your company’s Zof account/)).toBeNull();
      learnMore("Test my checkout flow");
      expect(screen.queryAllByRole("link")).toHaveLength(0);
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
      renderSection();
      expect(
        await screen.findByText("Couldn’t reach Zof right now. Neutral keeps working without Zof."),
      ).toBeTruthy();
      expectCouldntCheck();
    });

    it("checks again on Retry and shows the answer", async () => {
      answer(200, { connected: false, state: "couldnt_check", reason: "unavailable" });
      renderSection();
      const retry = await screen.findByRole("button", { name: "Retry" });
      answer(200, CONNECTED);
      fireEvent.click(retry);
      expect(
        await screen.findByText("Connected to Example Co · usage comes from your Zof credits."),
      ).toBeTruthy();
      expect(screen.queryByText(/Couldn’t reach Zof/)).toBeNull();
      expect(consoleHref("Test my checkout flow")).toBe(ROUTES["Test my checkout flow"]);
    });

    it("waits until the server will ask Zof again, then lets Retry check", async () => {
      answer(200, {
        connected: false,
        state: "couldnt_check",
        reason: "rate_limited",
        retry_in: 1,
      });
      renderSection();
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
      renderSection();
      const retry = await screen.findByRole<HTMLButtonElement>("button", { name: "Retry" });
      expect(retry.disabled).toBe(false);
      expect(screen.queryByText(/You can retry at/)).toBeNull();
    });
  });

  it("reads an older server's not-bound reason as not connected", async () => {
    answer(200, { connected: false, reason: "workspace_not_bound" });
    renderSection();
    expect(await screen.findByRole("button", { name: "Connect to Zof" })).toBeTruthy();
  });

  it.each([
    ["revoked", "Zof was disconnected from this workspace. Connect it again to use it."],
    ["expired", "This workspace’s Zof connection expired. Connect it again to use it."],
  ])("says the connection was %s and offers to connect again", async (state, copy) => {
    answer(200, { connected: false, state, reason: `credential_${state}` });
    renderSection();
    expect(await screen.findByText(copy)).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Connect to Zof" })).toBeTruthy();
    expect(screen.queryByText(/Couldn’t reach Zof/)).toBeNull();
  });

  it("explains each test over the page, with one step: connect Zof", async () => {
    answer(200, { connected: false, state: "not_connected" });
    renderSection();
    await screen.findByRole("button", { name: "Connect to Zof" });
    for (const test of ZOF_TESTS) {
      const dialog = learnMore(test.title);
      expect(dialog.textContent).toContain(test.details);
      expect(dialog.textContent).toContain("You run this test in the Zof console, not in Neutral.");
      expect(within(dialog).queryByRole("link")).toBeNull();
      expect(within(dialog).getByRole("button", { name: "Connect to Zof" })).toBeTruthy();
      fireEvent.keyDown(dialog, { key: "Escape" });
      expect(screen.queryByRole("dialog")).toBeNull();
    }
  });

  it("gives focus back to the card when the explanation closes", async () => {
    answer(200, { connected: false, state: "not_connected" });
    renderSection();
    await screen.findByRole("button", { name: "Connect to Zof" });
    const card = screen.getByRole("button", { name: /Test my Android app/ });
    card.focus();
    fireEvent.click(card);
    const dialog = screen.getByRole("dialog");
    await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(document.activeElement).toBe(card));
  });

  it("offers Connect, not the setup guide, on a server set up for Zof with no credential yet", async () => {
    answer(200, { connected: false, state: "not_connected", reason: "instance_not_connected" });
    renderSection();
    expect(await screen.findByRole("button", { name: "Connect to Zof" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Connect Zof" })).toBeNull();
  });

  it("tells an admin to set the credential cipher instead of offering a Connect that fails", async () => {
    answer(200, {
      connected: false,
      state: "not_connected",
      reason: "credential_store_not_configured",
    });
    renderSection();
    expect(await screen.findByText(/ZOF_NEUTRAL_CREDENTIAL_CIPHER/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "See the setup guide" }).getAttribute("href")).toMatch(
      /zof-setup\.md$/,
    );
    expect(screen.queryByRole("button", { name: "Connect to Zof" })).toBeNull();
  });

  it("still lets a member ask an admin when the credential store is missing", async () => {
    admin.value = false;
    answer(200, {
      connected: false,
      state: "not_connected",
      reason: "credential_store_not_configured",
    });
    renderSection();
    expect(await screen.findByRole("button", { name: "Ask an admin to connect Zof" })).toBeTruthy();
    expect(screen.queryByText(/ZOF_NEUTRAL_CREDENTIAL_CIPHER/)).toBeNull();
  });

  it("sends a self-hosted server's viewer to the setup guide", async () => {
    answer(200, { connected: false, state: "not_configured" });
    renderSection("page", []);
    const link = await screen.findByRole("link", { name: "Connect Zof" });
    expect(link.getAttribute("href")).toMatch(/^https:/);
    expect(link.getAttribute("target")).toBe("_blank");
  });

  it("lets a member ask an admin instead", async () => {
    admin.value = false;
    answer(200, { connected: false, state: "not_connected" });
    renderSection();
    await screen.findByRole("button", { name: "Ask an admin to connect Zof" });
    expect(fetchMock.mock.calls.map(([url]) => url)).not.toContain("/v1/zof/connect");
    const dialog = learnMore("Find my security holes");
    expect(
      within(dialog).getByRole("button", { name: "Ask an admin to connect Zof" }),
    ).toBeTruthy();
    expect(within(dialog).queryByRole("link")).toBeNull();
  });

  it("opens each test's Zof console page when connected", async () => {
    answer(200, CONNECTED);
    renderSection();
    expect(
      await screen.findByText("Connected to Example Co · usage comes from your Zof credits."),
    ).toBeTruthy();
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    for (const [title, href] of Object.entries(ROUTES)) expect(consoleHref(title)).toBe(href);
  });

  it("only explains when connected without a console address", async () => {
    answer(200, { ...CONNECTED, console_origin: null });
    renderSection();
    await screen.findByText(/Connected to Example Co/);
    const dialog = learnMore("Test my checkout flow");
    expect(within(dialog).queryByRole("link")).toBeNull();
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
      const card = screen.getByRole("button", { name: new RegExp(title) });
      return card.querySelector("[data-slot=card-badge]")?.textContent ?? null;
    }

    describe("Link your Zof account", () => {
      afterEach(() => window.history.replaceState(null, "", "/"));

      it("offers a not-linked person to link, and goes to the console", async () => {
        const approval = "https://console.example.test/connect/neutral/link?nonce=abc";
        fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
          if (url === "/v1/zof/link" && init?.method === "POST") {
            return Response.json({ console_url: approval, expires_in: 600 });
          }
          if (url === "/v1/zof/test-availability") {
            return Response.json({ ...ALL_STATES, actor_status: "not_linked" });
          }
          return Response.json(CONNECTED);
        });
        renderSection();
        fireEvent.click(await screen.findByRole("button", { name: "Link your Zof account" }));
        await waitFor(() => expect(openConsole).toHaveBeenCalledWith(approval));
      });

      it.each([
        ["instance_credential_required", 409, "Couldn’t link your Zof account. Try again."],
        [
          "return_url_not_configured",
          503,
          "Set ZOF_NEUTRAL_ACCOUNTS_BASE_URL to this server’s https address",
        ],
      ])("says when linking couldn't start (%s)", async (code, status, copy) => {
        fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
          if (url === "/v1/zof/link" && init?.method === "POST") {
            return Response.json({ code }, { status });
          }
          if (url === "/v1/zof/test-availability") {
            return Response.json({ ...ALL_STATES, actor_status: "not_linked" });
          }
          return Response.json(CONNECTED);
        });
        renderSection();
        fireEvent.click(await screen.findByRole("button", { name: "Link your Zof account" }));
        await waitFor(() => expect(document.body.textContent).toContain(copy));
        expect(openConsole).not.toHaveBeenCalled();
      });

      it("shows a linked person as linked, with the console to manage it", async () => {
        serve({ ...ALL_STATES, actor_status: "linked" });
        renderSection();
        expect(await screen.findByText("Your Zof account is linked.")).toBeTruthy();
        expect(screen.getByRole("link", { name: "Manage in Zof" }).getAttribute("href")).toBe(
          "https://console.example.test",
        );
        expect(screen.queryByRole("button", { name: "Link your Zof account" })).toBeNull();
      });

      it("offers a linked person Run on the cards Neutral can start, and the console for the rest", async () => {
        serve({ ...ALL_STATES, actor_status: "linked" });
        renderSection();
        await screen.findByText("Your Zof account is linked.");
        for (const test of ZOF_TESTS) {
          const dialog = learnMore(test.title);
          if (test.kind === "website") await within(dialog).findByLabelText("Routine name");
          const runnable = ["website", "desktop", "mobile"].includes(test.kind);
          expect(within(dialog).queryByRole("button", { name: "Run" }) !== null).toBe(runnable);
          expect(dialog.textContent?.includes("Run it here as yourself")).toBe(runnable);
          fireEvent.keyDown(dialog, { key: "Escape" });
        }
      });

      it("shows the link state even when there are no badges", async () => {
        serve({ tests: {}, expires_in: 0, actor_status: "not_linked" });
        renderSection();
        expect(await screen.findByRole("button", { name: "Link your Zof account" })).toBeTruthy();
      });

      it("offers nothing when the server doesn't say", async () => {
        serve({ ...ALL_STATES, actor_status: "maybe" });
        renderSection();
        await screen.findByText(/Connected to Example Co/);
        await waitFor(() => expect(badgeOf("Test my checkout flow")).toBe("Ready"));
        expect(screen.queryByRole("button", { name: "Link your Zof account" })).toBeNull();
        expect(screen.queryByText("Your Zof account is linked.")).toBeNull();
      });

      it("says nothing was linked when the console sends back a failure", async () => {
        window.history.replaceState(null, "", "/tests?zof_link=couldnt_link");
        serve({ ...ALL_STATES, actor_status: "not_linked" });
        renderSection("page");
        expect(
          await screen.findByText("Couldn’t link your Zof account. Nothing was linked. Try again."),
        ).toBeTruthy();
        expect(window.location.search).toBe("");
      });
    });

    it("shows each state's copy on the card and links to the console page it names", async () => {
      serve(ALL_STATES);
      renderSection();
      expect(await screen.findByText("Ready")).toBeTruthy();
      expect(badgeOf("Test my checkout flow")).toBe("Ready");
      expect(badgeOf("Test my Android app")).toBe("Set up first");
      expect(badgeOf("Try my app on a clean machine")).toBe("Not turned on");
      expect(badgeOf("Find my security holes")).toBe("Coming soon");
      expect(badgeOf("Red-team my AI agent")).toBe("Out of credits");
      expect(badgeOf("Check this pull request")).toBe("Payment overdue");
      expect(consoleHref("Test my Android app")).toBe(
        "https://console.example.test/mobile-tests/apps/new",
      );
      expect(consoleHref("Try my app on a clean machine")).toBe(
        "https://console.example.test/settings/features#desktop",
      );
      expect(consoleHref("Find my security holes")).toBe(ROUTES["Find my security holes"]);
    });

    it("says Cap reached for a paused cap", async () => {
      serve({ tests: { code: { state: "paused", reason: "cap", link: null } }, expires_in: 60 });
      renderSection();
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
      renderSection();
      await screen.findByText("Ready");
      expect(badgeOf("Test my checkout flow")).toBeNull();
      expect(badgeOf("Test my Android app")).toBeNull();
      expect(consoleHref("Test my Android app")).toBe(ROUTES["Test my Android app"]);
      expect(screen.getAllByText("Ready")).toHaveLength(1);
    });

    it("shows the 1a cards with no badges when the read fails", async () => {
      serve({ code: "unavailable" }, 503);
      renderSection();
      await screen.findByText(/Connected to Example Co/);
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith("/v1/zof/test-availability", expect.anything()),
      );
      expect(document.querySelector("[data-slot=card-badge]")).toBeNull();
    });

    it("never asks for badges when not connected", async () => {
      answer(200, { connected: false, state: "not_connected" });
      renderSection();
      await screen.findByRole("button", { name: "Connect to Zof" });
      expect(fetchMock.mock.calls.map(([url]) => url)).not.toContain("/v1/zof/test-availability");
      expect(document.querySelector("[data-slot=card-badge]")).toBeNull();
    });

    it("keeps badge and pill on one row of a 390 px card", async () => {
      serve(ALL_STATES);
      renderSection();
      const badge = await screen.findByText("Payment overdue");
      const row = badge.parentElement!;
      expect(row.className).toContain("shrink-0");
      expect(badge.className).toContain("whitespace-nowrap");
      expect(row.querySelector("[data-slot=card-pill]")).not.toBeNull();
    });
  });

  describe("home before Zof is set up", () => {
    const TEASER = "Zof can test your app like a real customer.";

    function expectTeaserOnly() {
      expect(screen.getByText(TEASER)).toBeTruthy();
      expect(screen.getByRole("link", { name: "See Tests" }).getAttribute("href")).toBe("/tests");
      expect(screen.queryByText("Test my checkout flow")).toBeNull();
      expect(screen.queryByRole("link", { name: "Connect Zof" })).toBeNull();
    }

    it("shows one line linking to the Tests page, not the six cards", async () => {
      answer(200, { connected: false, state: "not_configured", reason: "not_configured" });
      renderSection();
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith("/v1/zof/status", expect.anything()),
      );
      expectTeaserOnly();
    });

    it("shows the line while the status is loading", () => {
      fetchMock.mockReturnValue(new Promise(() => {}));
      renderSection();
      expectTeaserOnly();
    });

    it.each([
      [
        "set up but not connected",
        { connected: false, state: "not_connected", reason: "instance_not_connected" },
      ],
      ["connected", CONNECTED],
      ["couldn't check", { connected: false, state: "couldnt_check", reason: "timeout" }],
    ])("shows the six cards when Zof is %s", async (_, body) => {
      answer(200, body);
      renderSection();
      expect(await screen.findByText("Test my checkout flow")).toBeTruthy();
      expect(screen.queryByText(TEASER)).toBeNull();
    });

    it("remembers Hide on the line", () => {
      fetchMock.mockReturnValue(new Promise(() => {}));
      const { unmount } = renderSection();
      fireEvent.click(screen.getByRole("button", { name: "Hide" }));
      expect(screen.queryByText(TEASER)).toBeNull();
      expect(window.localStorage.getItem(ZOF_TESTS_HIDDEN_STORAGE_KEY)).toBe("true");
      unmount();
      renderSection();
      expect(screen.queryByText(TEASER)).toBeNull();
    });
  });

  it("remembers Hide on the home screen", async () => {
    answer(200, { connected: false });
    const { unmount } = renderSection();
    fireEvent.click(screen.getByRole("button", { name: "Hide" }));
    expect(screen.queryByText("Test my checkout flow")).toBeNull();
    expect(window.localStorage.getItem(ZOF_TESTS_HIDDEN_STORAGE_KEY)).toBe("true");
    unmount();
    renderSection();
    expect(screen.queryByText("Test my checkout flow")).toBeNull();
  });

  it("always shows on the Tests page and can bring it back to the home screen", async () => {
    window.localStorage.setItem(ZOF_TESTS_HIDDEN_STORAGE_KEY, "true");
    answer(200, { connected: false });
    renderSection("page");
    expect(screen.getByText("Test my checkout flow")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Hide" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show on home" }));
    await waitFor(() =>
      expect(window.localStorage.getItem(ZOF_TESTS_HIDDEN_STORAGE_KEY)).toBeNull(),
    );
  });

  describe("Connect to Zof", () => {
    const APPROVAL = "https://console.example.test/connect/neutral?nonce=abc";
    type Route = (init?: RequestInit) => Response;

    function serve(routes: Record<string, Route>) {
      fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
        const route = routes[`${init?.method ?? "GET"} ${url}`];
        if (route) return route(init);
        if (url === "/v1/zof/connect") return Response.json({ pending: false });
        return Response.json({ connected: false, state: "not_connected" });
      });
    }

    function calls(): string[] {
      return fetchMock.mock.calls.map(
        ([url, init]) => `${(init as RequestInit | undefined)?.method ?? "GET"} ${url}`,
      );
    }

    afterEach(() => window.history.replaceState(null, "", "/"));

    it("asks the server for the approval page and goes there", async () => {
      serve({
        "POST /v1/zof/connect": () => Response.json({ console_url: APPROVAL, expires_in: 600 }),
      });
      renderSection();
      fireEvent.click(await screen.findByRole("button", { name: "Connect to Zof" }));
      await waitFor(() => expect(openConsole).toHaveBeenCalledWith(APPROVAL));
      const post = fetchMock.mock.calls.find(
        ([url, init]) => url === "/v1/zof/connect" && init?.method === "POST",
      );
      expect(post).toBeDefined();
      expect((post![1] as RequestInit).headers).toEqual({ "Content-Type": "application/json" });
    });

    it.each([
      [503, { code: "unavailable" }, "Couldn’t connect to Zof. Try again."],
      [409, { code: "invalid_answer" }, "Couldn’t connect to Zof. Try again."],
      [200, { console_url: "javascript:alert(1)" }, "Couldn’t connect to Zof. Try again."],
      [403, { code: "refused" }, "Only an admin can connect Zof."],
      [
        503,
        { code: "credential_store_not_configured" },
        "This server needs a credential store key before it can connect.",
      ],
      [
        503,
        { code: "return_url_not_configured" },
        "Set ZOF_NEUTRAL_ACCOUNTS_BASE_URL to this server’s https address",
      ],
    ])("says it couldn't connect on a %i answer, never connected", async (status, body, copy) => {
      serve({ "POST /v1/zof/connect": () => Response.json(body, { status }) });
      renderSection();
      fireEvent.click(await screen.findByRole("button", { name: "Connect to Zof" }));
      expect((await screen.findByRole("alert")).textContent).toContain(copy);
      expect(openConsole).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "Connect to Zof" })).toBeTruthy();
    });

    it("shows a pending connect with its approval page and Cancel", async () => {
      let pending = true;
      serve({
        "GET /v1/zof/connect": () =>
          Response.json(
            pending
              ? { pending: true, console_url: APPROVAL, expires_in: 500 }
              : { pending: false },
          ),
        "POST /v1/zof/connect/cancel": () => {
          pending = false;
          return Response.json({ pending: false });
        },
      });
      renderSection();
      expect(await screen.findByText("Waiting for approval in Zof.")).toBeTruthy();
      expect(screen.getByRole("link", { name: "Open approval page" }).getAttribute("href")).toBe(
        APPROVAL,
      );
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(await screen.findByRole("button", { name: "Connect to Zof" })).toBeTruthy();
      expect(calls()).toContain("POST /v1/zof/connect/cancel");
    });

    it("shows Connected after the console sends the admin back", async () => {
      window.history.replaceState(null, "", "/tests?zof_connect=connected&tab=1");
      answer(200, CONNECTED);
      renderSection("page");
      expect(await screen.findByText("Zof is connected.")).toBeTruthy();
      expect(window.location.search).toBe("?tab=1");
    });

    it("never says connected until the status read agrees", async () => {
      window.history.replaceState(null, "", "/tests?zof_connect=connected");
      answer(200, { connected: false, state: "not_connected" });
      renderSection("page");
      expect(await screen.findByText("Zof approved the connection. Checking it…")).toBeTruthy();
      expect(screen.queryByText("Zof is connected.")).toBeNull();
    });

    it.each(["couldnt_connect", "something_else"])(
      "says nothing was connected for %s",
      async (flag) => {
        window.history.replaceState(null, "", `/tests?zof_connect=${flag}`);
        answer(200, { connected: false, state: "not_connected" });
        renderSection("page");
        expect(
          await screen.findByText("Couldn’t connect to Zof. Nothing was connected. Try again."),
        ).toBeTruthy();
        expect(window.location.search).toBe("");
      },
    );
  });
});
