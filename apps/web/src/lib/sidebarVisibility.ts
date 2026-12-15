// Whether a page shows its sidebar (a file tree), remembered per device under the page's key.

export function readSidebarVisible(storageKey: string, fallback: boolean): boolean {
  return readStoredSidebarVisible(storageKey) ?? fallback;
}

/** The remembered choice, or ``null`` when there is none (or storage can't be read). */
export function readStoredSidebarVisible(storageKey: string): boolean | null {
  try {
    const stored = window.localStorage.getItem(storageKey);
    if (stored === "true") return true;
    if (stored === "false") return false;
  } catch {
    // Unreadable storage counts as no choice.
  }
  return null;
}

export function writeSidebarVisible(storageKey: string, visible: boolean): void {
  try {
    window.localStorage.setItem(storageKey, String(visible));
  } catch {
    // A storage failure only loses the preference.
  }
}
