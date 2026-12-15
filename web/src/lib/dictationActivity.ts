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

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useDictating(): boolean {
  return useSyncExternalStore(subscribe, isDictating, () => false);
}
