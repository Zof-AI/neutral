import { afterEach, describe, expect, it, vi } from "vitest";

import { approvalSendFailureReason, describeApprovalFailure } from "./approvalSendFailure";
import { ApiError } from "./sessionsApi";

afterEach(() => {
  vi.restoreAllMocks();
});

describe("approvalSendFailureReason", () => {
  it("reads a 403 as a read-only viewer", () => {
    expect(approvalSendFailureReason(new ApiError("forbidden", 403, null))).toBe("forbidden");
  });

  it.each([
    [{ allow_auto_mode: true }, undefined],
    [{ allow_all_edits: true }, undefined],
    [{ allow_directories: true }, undefined],
    [{ remember: true }, undefined],
    [{ answer: "Always allow" }, undefined],
    [undefined, { persist: "session" }],
  ])("reads a 403 on a wider grant as the owner's alone (%j, %j)", (content, meta) => {
    const refused = new ApiError("forbidden", 403, null);
    expect(approvalSendFailureReason(refused, content, meta)).toBe("owner");
  });

  it("keeps the server's sentence when only one approval is allowed", () => {
    const refused = new ApiError("In a room, an approval covers this one request.", 403, null);
    expect(describeApprovalFailure(refused, { allow_auto_mode: true })).toEqual({
      reason: "owner",
      detail: "In a room, an approval covers this one request.",
    });
  });

  it("keeps the server's sentence when it refuses a plain answer", () => {
    const refused = new ApiError("Approve this in the browser.", 403, null);
    expect(describeApprovalFailure(refused)).toEqual({
      reason: "forbidden",
      detail: "Approve this in the browser.",
    });
  });

  it("reads other HTTP errors as a plain failure", () => {
    expect(approvalSendFailureReason(new ApiError("boom", 500, null))).toBe("failed");
  });

  it("keeps the server's sentence when the request isn't the one waiting any more", () => {
    for (const status of [404, 409]) {
      expect(describeApprovalFailure(new ApiError("This request changed.", status, null))).toEqual({
        reason: "changed",
        detail: "This request changed.",
      });
    }
  });

  it("reads a network error as offline", () => {
    expect(approvalSendFailureReason(new TypeError("Failed to fetch"))).toBe("offline");
  });

  it("reads any failure while the browser reports offline as offline", () => {
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
    expect(approvalSendFailureReason(new Error("aborted"))).toBe("offline");
  });

  it("reads anything else as a plain failure", () => {
    expect(approvalSendFailureReason(new Error("unexpected"))).toBe("failed");
  });
});
