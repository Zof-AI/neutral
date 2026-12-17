import { useSyncExternalStore } from "react";

// How many microphones are taking dictation; normally none or one.
let active = 0;
const listeners = new Set<() => void>();

function change(by: 1 | -1) {
  active += by;
  for (const listener of listeners) listener();
}

export function isDictating(): boolean {
  return active > 0;
}

/** Marks dictation as running until the returned function is called. */
export function markDictating(): () => void {
  change(1);
  return () => change(-1);
}

const SYSTEM_DICTATION_LIMIT_MS = 60_000;

/** The system's own dictation never says when it ends, so the next key, click or minute does. */
export function markSystemDictating(): void {
  const stop = markDictating();
  const done = new AbortController();
  const end = () => {
    if (done.signal.aborted) return;
    done.abort();
    clearTimeout(timer);
    stop();
  };
  const timer = setTimeout(end, SYSTEM_DICTATION_LIMIT_MS);
  window.addEventListener("keydown", end, { signal: done.signal });
  window.addEventListener("pointerdown", end, { signal: done.signal });
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useDictating(): boolean {
  return useSyncExternalStore(subscribe, isDictating, () => false);
}
