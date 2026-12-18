import { beforeEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "./identity";
import { authenticatedFetch } from "./identity";
import { ConnectorsApiError, listConnectors, setWorkspaceRules } from "./connectorsApi";

vi.mock("./identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

beforeEach(() => vi.mocked(authenticatedFetch).mockReset());

it("keeps the server's reason and message and adds when to retry on a 503", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValue(
    new Response(JSON.stringify({ reason: "store_unavailable", message: "Not saved." }), {
      status: 503,
      headers: { "Retry-After": "5" },
    }),
  );
  const error = await listConnectors().catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ConnectorsApiError);
  expect(error).toMatchObject({ reason: "store_unavailable", status: 503, retryAfter: 5 });
  expect((error as ConnectorsApiError).message).toBe("Not saved. Try again in 5 seconds.");
  expect((error as ConnectorsApiError).retryable).toBe(true);
});

it("answers a network failure and a body that isn't JSON without a blank message", async () => {
  vi.mocked(authenticatedFetch).mockRejectedValueOnce(new TypeError("Failed to fetch"));
  await expect(listConnectors()).rejects.toThrow("Could not reach the server");
  vi.mocked(authenticatedFetch).mockResolvedValueOnce(new Response("<html>", { status: 502 }));
  await expect(listConnectors()).rejects.toThrow("The server could not answer");
});

it("changes one tool on any server, and says when a server is too old for a whole group", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValueOnce(new Response("{}", { status: 200 }));
  await setWorkspaceRules("notes", { search: "ask" });
  expect(vi.mocked(authenticatedFetch).mock.calls[0]![0]).toBe(
    "/v1/connectors/notes/tools/search/rule",
  );
  vi.mocked(authenticatedFetch).mockResolvedValueOnce(
    new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 }),
  );
  await expect(setWorkspaceRules("notes", { search: "ask", drop: "ask" })).rejects.toThrow(
    "too old to change a whole group",
  );
});
