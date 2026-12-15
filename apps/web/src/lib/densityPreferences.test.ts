import { afterEach, describe, expect, it } from "vitest";
import { setEmbedScopeRoot } from "./host";
import {
  applyStoredDensity,
  DENSITY_DEFAULT,
  DENSITY_STORAGE_KEY,
  readDensity,
  setDensity,
} from "./densityPreferences";

afterEach(() => {
  localStorage.clear();
  setEmbedScopeRoot(null);
  document.documentElement.removeAttribute("data-density");
});

describe("densityPreferences", () => {
  it("defaults to comfortable, today's spacing", () => {
    expect(DENSITY_DEFAULT).toBe("comfortable");
    expect(readDensity()).toBe("comfortable");
  });

  it("persists a choice and stamps it on the style root", () => {
    setDensity("compact");
    expect(localStorage.getItem(DENSITY_STORAGE_KEY)).toBe("compact");
    expect(readDensity()).toBe("compact");
    expect(document.documentElement.dataset.density).toBe("compact");
  });

  it("stores nothing for the default", () => {
    setDensity("spacious");
    setDensity("comfortable");
    expect(localStorage.getItem(DENSITY_STORAGE_KEY)).toBeNull();
    expect(document.documentElement.dataset.density).toBe("comfortable");
  });

  it("falls back to comfortable for an unknown stored value", () => {
    localStorage.setItem(DENSITY_STORAGE_KEY, "tiny");
    applyStoredDensity();
    expect(readDensity()).toBe("comfortable");
    expect(document.documentElement.dataset.density).toBe("comfortable");
  });

  it("applies to the embed scope root when embedded", () => {
    const scope = document.createElement("div");
    setEmbedScopeRoot(scope);
    localStorage.setItem(DENSITY_STORAGE_KEY, "spacious");
    applyStoredDensity();
    expect(scope.dataset.density).toBe("spacious");
    expect(document.documentElement.dataset.density).toBeUndefined();
  });
});
