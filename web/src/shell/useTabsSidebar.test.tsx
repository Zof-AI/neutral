import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useTabsSidebar } from "./useTabsSidebar";

const touch = vi.hoisted(() => ({ client: false }));
vi.mock("@/hooks/useTouchClient", () => ({ useTouchClient: () => touch.client }));

afterEach(() => {
  touch.client = false;
});

function shown(features: Record<string, boolean>) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features }}>
      {children}
    </CapabilitiesProvider>
  );
  return renderHook(() => useTabsSidebar(), { wrapper }).result.current;
}

it("follows the server's flag, except on touch clients", () => {
  expect(shown({ workspace_sidebar_v2: true })).toBe(true);
  expect(shown({ workspace_sidebar_v2: false })).toBe(false);
  touch.client = true;
  expect(shown({ workspace_sidebar_v2: true })).toBe(false);
});

it("keeps the classic sidebar where the server offers a Chrome browser tab, which only it has", () => {
  expect(shown({ workspace_sidebar_v2: true, chrome_browser: true })).toBe(false);
});
