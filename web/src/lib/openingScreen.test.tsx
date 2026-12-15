import { readFileSync } from "node:fs";
import path from "node:path";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PageLoading as PageLoadingComponent } from "@/components/PageLoading";
import type * as OpeningScreen from "./openingScreen";

const INDEX_HTML = readFileSync(path.resolve(__dirname, "../../index.html"), "utf8");

const ZIP_CSS = readFileSync(path.resolve(__dirname, "../components/zip/zip.css"), "utf8");

let PageLoading: typeof PageLoadingComponent;
let releaseBootOpeningScreen: typeof OpeningScreen.releaseBootOpeningScreen;
let holdOpeningScreenForSignIn: typeof OpeningScreen.holdOpeningScreenForSignIn;
let REACHED_APP_KEY: string;
let rememberOpeningColors: typeof OpeningScreen.rememberOpeningColors;
let listeners: AbortController;

/** Draws index.html's page and runs its inline scripts, like opening the address. */
function openPage({ prefersDark = false } = {}) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.includes("dark") && prefersDark,
  }));
  const page = new DOMParser().parseFromString(INDEX_HTML, "text/html");
  document.documentElement.className = page.documentElement.className;
  document.documentElement.removeAttribute("style");
  document.body.innerHTML = page.body.innerHTML;
  const listen = (type: string, listener: EventListener, capture?: boolean) =>
    window.addEventListener(type, listener, { capture, signal: listeners.signal });
  for (const script of page.querySelectorAll("script:not([type])")) {
    new Function("addEventListener", script.textContent)(listen);
  }
}

const opening = () => document.getElementById("opening");
const character = () => document.querySelector<HTMLElement>(".opening-content")!;
const message = () => document.getElementById("opening-message")!.textContent;
const tryAgain = () => screen.queryByRole("button", { name: "Try again" });

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  vi.resetModules();
  listeners = new AbortController();
  localStorage.clear();
  ({ PageLoading } = await import("@/components/PageLoading"));
  ({
    holdOpeningScreenForSignIn,
    REACHED_APP_KEY,
    releaseBootOpeningScreen,
    rememberOpeningColors,
  } = await import("./openingScreen"));
});

afterEach(() => {
  cleanup();
  listeners.abort();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  delete window.zofNeutralOpening;
  document.documentElement.className = "";
  document.documentElement.removeAttribute("style");
  document.body.innerHTML = "";
});

describe("opening screen", () => {
  it("is in the page itself, named, and says Loading once", () => {
    openPage();
    expect(opening()).toHaveTextContent("Neutral");
    expect(screen.getAllByText("Loading")).toHaveLength(1);
    expect(tryAgain()).toBeNull();
    // Pictures are placeholders the build fills in, so nothing here asks for another request.
    const screenHtml = INDEX_HTML.slice(INDEX_HTML.indexOf("<style>"));
    expect(screenHtml).not.toMatch(/@import|url\(/);
    for (const [, source] of screenHtml.matchAll(/<img[^>]*src="([^"]*)"/g)) {
      expect(source).toMatch(/^%ZIP_\w+%$/);
    }
  });

  it("says it is still connecting only after 8 seconds", () => {
    openPage();
    vi.advanceTimersByTime(7999);
    expect(message()).toBe("");
    vi.advanceTimersByTime(1);
    expect(message()).toBe("Still connecting…");
    expect(opening()).toHaveAttribute("data-state", "slow");
    expect(tryAgain()).toBeNull();
  });

  it("offers Try again when the app's script can't load", () => {
    openPage();
    document.querySelector('script[type="module"]')!.dispatchEvent(new Event("error"));
    expect(message()).toContain("couldn’t load");
    expect(tryAgain()).toBeVisible();
    vi.advanceTimersByTime(10_000);
    expect(message()).toContain("couldn’t load");
  });

  it("offers Try again when the app stops while starting, but ignores other scripts", () => {
    openPage();
    const errorIn = (filename: string) =>
      window.dispatchEvent(new ErrorEvent("error", { filename }));
    errorIn("chrome-extension://abc/content.js");
    expect(tryAgain()).toBeNull();
    errorIn(`${location.origin}/assets/index.js`);
    expect(tryAgain()).toBeVisible();
  });

  it("fades out as soon as the app is ready, without blocking it", async () => {
    openPage();
    await act(async () => releaseBootOpeningScreen());
    expect(opening()).toHaveClass("leaving");
    expect(document.documentElement).not.toHaveClass("opening");
    opening()!.dispatchEvent(new Event("animationend"));
    expect(opening()).toBeNull();
  });

  it("fades with an animation, which the theme provider's transition block can't stop", () => {
    const leaving = INDEX_HTML.split("#opening.leaving {")[1]!.split("}")[0]!;
    expect(leaving).toContain("animation: opening-leave");
    expect(leaving).not.toMatch(/transition\s*:/);
  });

  it("is gone even if the browser never reports the end of the fade", async () => {
    openPage();
    await act(async () => releaseBootOpeningScreen());
    vi.advanceTimersByTime(1000);
    expect(opening()).toBeNull();
  });

  it("waits for sign-in on a first visit, and stays on the way there", async () => {
    openPage();
    const hide = vi.spyOn(window.zofNeutralOpening!, "hide");
    let answer = () => {};
    const settled = new Promise<void>((resolve) => {
      answer = resolve;
    });
    holdOpeningScreenForSignIn(
      settled,
      () => true,
      () => false,
    );
    await act(async () => releaseBootOpeningScreen());
    expect(hide).not.toHaveBeenCalled();
    await act(async () => answer());
    expect(hide).not.toHaveBeenCalled();
  });

  it("leaves once a first visitor turns out to be signed in, and doesn't wait next time", async () => {
    openPage();
    const hide = vi.spyOn(window.zofNeutralOpening!, "hide");
    holdOpeningScreenForSignIn(
      Promise.resolve(),
      () => false,
      () => false,
    );
    await act(async () => releaseBootOpeningScreen());
    expect(hide).toHaveBeenCalledOnce();
    expect(localStorage.getItem(REACHED_APP_KEY)).toBe("true");
  });

  it("leaves for the sign-in page without counting it as having got in", async () => {
    localStorage.setItem("zof-neutral:reached-app", "true");
    openPage();
    const hide = vi.spyOn(window.zofNeutralOpening!, "hide");
    holdOpeningScreenForSignIn(
      Promise.resolve(),
      () => false,
      () => true,
    );
    await act(async () => releaseBootOpeningScreen());
    expect(hide).toHaveBeenCalledOnce();
    expect(localStorage.getItem(REACHED_APP_KEY)).toBeNull();
  });

  it("doesn't keep someone waiting who got in last time", async () => {
    localStorage.setItem("zof-neutral:reached-app", "true");
    openPage();
    const hide = vi.spyOn(window.zofNeutralOpening!, "hide");
    holdOpeningScreenForSignIn(
      new Promise(() => {}),
      () => false,
      () => false,
    );
    await act(async () => releaseBootOpeningScreen());
    expect(hide).toHaveBeenCalledOnce();
  });

  it("is gone at once when the app is ready before the character appears", async () => {
    openPage();
    character().style.opacity = "0";
    await act(async () => releaseBootOpeningScreen());
    expect(opening()).toBeNull();
  });

  it("stays the same screen while a loading page takes over, then leaves with it", async () => {
    openPage();
    const first = opening();
    const hide = vi.spyOn(window.zofNeutralOpening!, "hide");
    const show = vi.spyOn(window.zofNeutralOpening!, "show");
    const view = render(<PageLoading />, { reactStrictMode: true });
    await act(async () => releaseBootOpeningScreen());
    view.rerender(<PageLoading key="another route" />);
    await act(async () => {});
    expect(opening()).toBe(first);
    expect(show).not.toHaveBeenCalled();
    expect(hide).not.toHaveBeenCalled();
    // The wait is counted from opening the address, not from the takeover.
    vi.advanceTimersByTime(8000);
    expect(message()).toBe("Still connecting…");

    view.rerender(<p>ready</p>);
    await act(async () => {});
    vi.advanceTimersByTime(1000);
    expect(opening()).toBeNull();
  });

  it("comes back for a later whole-page load, such as the way to sign-in", async () => {
    openPage();
    await act(async () => releaseBootOpeningScreen());
    vi.advanceTimersByTime(80);
    render(<PageLoading />);
    await act(async () => {});
    vi.advanceTimersByTime(1000);
    expect(opening()).not.toBeNull();
    expect(opening()).not.toHaveClass("leaving");
    expect(message()).toBe("");
  });

  it.each([
    ["the system", null, true, "dark"],
    ["a saved dark theme on a light system", "dark", false, "dark"],
    ["a saved light theme on a dark system", "light", true, "light"],
  ])("starts in %s's colors", (_name, saved, prefersDark, expected) => {
    if (saved) localStorage.setItem("web-theme", saved);
    openPage({ prefersDark });
    expect(document.documentElement).toHaveClass(expected, "opening");
    expect(document.documentElement.style.colorScheme).toBe(expected);
  });

  it("starts in the palette last used", () => {
    document.documentElement.className = "dark";
    document.documentElement.style.setProperty("--background", "#282a36");
    document.documentElement.style.setProperty("--foreground", "#f8f8f2");
    rememberOpeningColors();
    window.dispatchEvent(new Event("pagehide"));
    localStorage.setItem("web-theme", "dark");
    openPage();
    const { style } = document.documentElement;
    expect(style.getPropertyValue("--opening-background")).toBe("#282a36");
    expect(style.getPropertyValue("--opening-foreground")).toBe("#f8f8f2");
  });

  it("stands still under reduced motion", () => {
    const reduced = INDEX_HTML.split("(prefers-reduced-motion: reduce)")[1]!;
    expect(reduced).toMatch(/\.opening-zip,\s+\.opening-zip \* \{\s+animation: none !important/);
    const moving = [...INDEX_HTML.matchAll(/([^{}]+)\{[^{}]*animation:[^;]*infinite/g)];
    expect(moving.length).toBeGreaterThan(0);
    for (const [, selector] of moving) expect(selector).toContain(".opening-zip");
  });

  it("draws Zip with the same proportions as the app", () => {
    const boxes = (css: string, prefix: string) =>
      ["body", "head", "hand-left", "hand-right", "slot"].map((part) =>
        css
          .split(`${prefix}${part} {`)[1]!
          .split("}")[0]!
          .replace(/inset: 0;|\s+/g, ""),
      );
    expect(boxes(INDEX_HTML, "      .opening-zip-")).toEqual(boxes(ZIP_CSS, "\n.zip-"));
  });
});
