declare global {
  interface Window {
    /** The opening screen drawn by index.html; absent when embedded in another page. */
    zofNeutralOpening?: { show: () => void; hide: () => void };
  }
}

/** Read by index.html before the first paint. */
export const OPENING_COLORS_KEY = "zof-neutral:opening-colors";

// index.html holds the screen itself until the app's first commit.
let holds = 1;
let shown = true;
let bootReleased = false;

// Settles once per commit, so one loading page replacing another keeps the same screen.
function settle() {
  queueMicrotask(() => {
    const wanted = holds > 0;
    if (wanted === shown) return;
    shown = wanted;
    if (wanted) window.zofNeutralOpening?.show();
    else window.zofNeutralOpening?.hide();
  });
}

export function hasOpeningScreen(): boolean {
  return window.zofNeutralOpening !== undefined;
}

/** Keeps the opening screen up, or brings it back, until the returned function is called. */
export function holdOpeningScreen(): () => void {
  let released = false;
  holds += 1;
  settle();
  return () => {
    if (released) return;
    released = true;
    holds -= 1;
    settle();
  };
}

/** The app has something to show; only loading pages hold the screen from here on. */
export function releaseBootOpeningScreen(): void {
  if (bootReleased) return;
  bootReleased = true;
  holds -= 1;
  settle();
}

/** Whether the last visit got into the app, rather than being sent to sign in. */
export const REACHED_APP_KEY = "zof-neutral:reached-app";

/**
 * Keeps the screen up until sign-in is settled, so a signed-out visitor doesn't see the app
 * flash by. Someone who got in last time isn't kept waiting.
 */
export function holdOpeningScreenForSignIn(
  settled: Promise<unknown>,
  leavingForSignIn: () => boolean,
  onSignInPage: () => boolean,
): void {
  let reachedBefore = false;
  try {
    reachedBefore = localStorage.getItem(REACHED_APP_KEY) === "true";
  } catch {
    // Without storage, treat it as a first visit.
  }
  const release = reachedBefore ? null : holdOpeningScreen();
  void settled.then(() => {
    const leaving = leavingForSignIn();
    try {
      // The sign-in page is part of the app too, but showing it isn't getting in.
      if (leaving || onSignInPage()) localStorage.removeItem(REACHED_APP_KEY);
      else localStorage.setItem(REACHED_APP_KEY, "true");
    } catch {
      // As above.
    }
    // On the way out the screen stays until the next page replaces it.
    if (!leaving) release?.();
  });
}

/** Saves the palette's colors on leaving, so the next opening screen starts in them. */
export function rememberOpeningColors(): void {
  window.addEventListener("pagehide", () => {
    const root = document.documentElement;
    const styles = getComputedStyle(root);
    const background = styles.getPropertyValue("--background").trim();
    const foreground = styles.getPropertyValue("--foreground").trim();
    if (!background || !foreground) return;
    try {
      const saved = JSON.parse(localStorage.getItem(OPENING_COLORS_KEY) ?? "{}");
      const mode = root.classList.contains("dark") ? "dark" : "light";
      localStorage.setItem(
        OPENING_COLORS_KEY,
        JSON.stringify({ ...saved, [mode]: [background, foreground] }),
      );
    } catch {
      // Without storage the next opening screen uses the default colors.
    }
  });
}
