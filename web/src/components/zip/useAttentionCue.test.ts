import { cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { parseEvent } from "@/lib/sse";
import { handleSessionEvent } from "@/store/chatStore";
import { useAttentionCue } from "./useAttentionCue";
import { playZipCue } from "./zipSound";

vi.mock("./zipSound", () => ({ playZipCue: vi.fn() }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function arrives(id: string) {
  const event = parseEvent("response.elicitation_request", {
    elicitation_id: id,
    params: { message: "Run this?" },
  });
  if (!event) throw new Error("the request did not parse");
  handleSessionEvent(event, "conv_1");
}

it("sounds once for a request that just arrived, not again on remount", () => {
  arrives("e1");
  const first = renderHook(() => useAttentionCue("e1", true));
  expect(playZipCue).toHaveBeenCalledExactlyOnceWith("attention");
  first.unmount();
  renderHook(() => useAttentionCue("e1", true));
  expect(playZipCue).toHaveBeenCalledOnce();
});

it("stays quiet for a request that was already waiting, or that someone else answers", () => {
  renderHook(() => useAttentionCue("old", true));
  arrives("e2");
  renderHook(() => useAttentionCue("e2", false));
  expect(playZipCue).not.toHaveBeenCalled();
});
