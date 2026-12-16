import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Host } from "@/hooks/useHosts";

import { HostLabel, HostStatus } from "./HostLabel";

const host = (overrides: Partial<Host> = {}): Host => ({
  host_id: "h1",
  name: "mac-laptop",
  owner: "alice",
  status: "online",
  ...overrides,
});

describe("HostStatus", () => {
  it("says Online in sentence case with the success token at secondary-text size", () => {
    render(<HostStatus status="online" />);
    const status = screen.getByText("Online");
    expect(status).toHaveClass("text-xs", "text-success");
    expect(status.className).not.toMatch(/uppercase|tracking-|text-\[10px\]|green-/);
  });

  it("says Offline in muted text", () => {
    render(<HostStatus status="offline" />);
    expect(screen.getByText("Offline")).toHaveClass("text-xs", "text-muted-foreground");
  });
});

describe("HostLabel", () => {
  it("shows the host name in the UI font, not a code font", () => {
    render(<HostLabel host={host()} />);
    expect(screen.getByText("mac-laptop")).not.toHaveClass("font-mono");
    expect(screen.getByText("Online")).toBeInTheDocument();
  });
});
