import { afterEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "./identity";
import { hasUnfinishedWork } from "./unfinishedWork";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));
const fetchMock = vi.mocked(authenticatedFetch);

afterEach(() => fetchMock.mockReset());

describe("hasUnfinishedWork", () => {
  it.each([
    ["a timer", Response.json({ working: true }), true],
    ["nothing", Response.json({ working: false }), false],
    ["an older server", new Response("{}", { status: 404 }), false],
    ["a server error", new Response("{}", { status: 502 }), true],
  ])("reads %s", async (_name, response, expected) => {
    fetchMock.mockResolvedValue(response);
    expect(await hasUnfinishedWork("conv 1")).toBe(expected);
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/v1/sessions/conv%201/unfinished-work");
  });

  it("counts no answer as work", async () => {
    fetchMock.mockRejectedValue(new Error("offline"));
    expect(await hasUnfinishedWork("conv_1")).toBe(true);
  });
});
