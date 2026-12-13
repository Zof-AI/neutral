import { beforeEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "./identity";
import { authenticatedFetch } from "./identity";
import {
  ConnectorsApiError,
  listConnectors,
  memberMayChoose,
  workspaceFloor,
  type ConnectorToolView,
} from "./connectorsApi";

vi.mock("./identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

beforeEach(() => vi.mocked(authenticatedFetch).mockReset());

const tool = (workspace_rule: string | null): ConnectorToolView => ({
  name: "t",
  risk: null,
  needs_review: false,
  workspace_rule,
  my_rule: null,
  effective_rule: "block",
  reason: "",
});

it("treats a missing or unreadable workspace rule as block, so members can only block", () => {
  for (const raw of [null, "Allow ", "yes"]) {
    expect(workspaceFloor(tool(raw))).toBe("block");
    expect(memberMayChoose(tool(raw), "ask")).toBe(false);
    expect(memberMayChoose(tool(raw), "block")).toBe(true);
  }
});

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
