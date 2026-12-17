import { useEffect, useState, useSyncExternalStore } from "react";
import { markdownToHtml } from "./copyMarkdown";
import { evidenceItems, resultWord, type EvidenceItem } from "./zofEvidence";
import type { ZofCheck } from "./zofVerification";

// "USD 25.50" reads better as "25.50 US dollars"; a currency Intl does not know stays as shown.
function spokenAmount(item: EvidenceItem): string {
  if (!item.amount) return item.value;
  const { cents, currency } = item.amount;
  try {
    return new Intl.NumberFormat("en", {
      style: "currency",
      currency,
      currencyDisplay: "name",
      minimumFractionDigits: cents % 100 === 0 ? 0 : 2,
      maximumFractionDigits: 2,
    }).format(cents / 100);
  } catch {
    return item.value;
  }
}

function sentence(text: string): string {
  const trimmed = text.trim();
  return /[.!?]$/.test(trimmed) ? trimmed : `${trimmed}.`;
}

/** What the Zof card shows, as sentences; the result word comes only from the verifier's status. */
export function zofCheckSpeech(check: ZofCheck): string {
  if (check.status === "running") return "Zof is checking the commit.";
  const parts = [`Zof result: ${resultWord(check.status)}.`];
  for (const item of evidenceItems(check)) {
    if (typeof item.label !== "string" || typeof item.value !== "string") continue;
    if (!item.label || !item.value) continue;
    if (item.kind === "reason") parts.push(sentence(item.value));
    else if (item.kind === "charge")
      parts.push(sentence(`Charge ${item.label}, ${spokenAmount(item)}`));
    else parts.push(sentence(`${item.label}: ${spokenAmount(item)}`));
  }
  return parts.join(" ");
}

// Longer inline code is an identifier a voice would spell out, so it is read as "code".
const SPOKEN_CODE_MAX_CHARS = 16;
const URL_TEXT = /^(?:https?:\/\/|www\.|mailto:)/i;

/** A reply's markdown as the words a listener needs: code, URLs, tables and footnotes are named, not spelled. */
export function markdownSpeechText(markdown: string): string {
  const template = document.createElement("template");
  template.innerHTML = markdownToHtml(markdown);
  const root = template.content;
  for (const notes of root.querySelectorAll("section[data-footnotes], section.footnotes")) {
    notes.remove();
  }
  for (const ref of root.querySelectorAll("sup")) {
    if (/^\s*\d+\s*$/.test(ref.textContent ?? "")) ref.remove();
  }
  for (const block of root.querySelectorAll("pre")) block.replaceWith(" Code block. ");
  for (const table of root.querySelectorAll("table")) table.replaceWith(" Table. ");
  for (const code of root.querySelectorAll("code")) {
    if ((code.textContent ?? "").length > SPOKEN_CODE_MAX_CHARS) code.replaceWith("code");
  }
  for (const link of root.querySelectorAll("a")) {
    const text = (link.textContent ?? "").trim();
    if (!text || URL_TEXT.test(text) || text === link.getAttribute("href"))
      link.replaceWith("link");
  }
  // Blocks render on their own lines; a space keeps their words from fusing in textContent.
  for (const block of root.querySelectorAll("p, li, h1, h2, h3, h4, h5, h6, blockquote, br")) {
    block.after(" ");
  }
  return (root.textContent ?? "")
    .replace(/↩/g, "")
    .replace(/\s+([.,;:!?])/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

/** One voice for read aloud: resolves when it finishes, and stops when `signal` aborts. */
export interface VoiceProvider {
  speak: (text: string, options: { signal: AbortSignal }) => Promise<void>;
}

function getSynth(): SpeechSynthesis | null {
  const synth = globalThis.speechSynthesis as SpeechSynthesis | undefined;
  return synth && typeof globalThis.SpeechSynthesisUtterance === "function" ? synth : null;
}

function hasVoices(): boolean {
  try {
    return (getSynth()?.getVoices().length ?? 0) > 0;
  } catch {
    return false;
  }
}

// Chrome cuts off utterances after about 15 seconds, so long text is spoken in short chunks.
const CHUNK_MAX_CHARS = 200;
// How often the watchdog checks that the browser is still speaking, and how many quiet checks end it.
const WATCHDOG_MS = 500;
const WATCHDOG_QUIET_CHECKS = 2;

/** Splits text at sentence ends, then at spaces, into chunks a browser voice speaks reliably. */
export function speechChunks(text: string): string[] {
  const chunks: string[] = [];
  let chunk = "";
  for (const word of text.trim().split(/\s+/)) {
    const next = chunk ? `${chunk} ${word}` : word;
    if (next.length > CHUNK_MAX_CHARS && chunk) {
      chunks.push(chunk);
      chunk = word;
    } else {
      chunk = next;
    }
    if (/[.!?]$/.test(chunk) && chunk.length > CHUNK_MAX_CHARS / 2) {
      chunks.push(chunk);
      chunk = "";
    }
  }
  if (chunk) chunks.push(chunk);
  return chunks;
}

// Held here so Chrome cannot garbage-collect the utterance and drop its end event.
const held: { utterance: SpeechSynthesisUtterance | null } = { utterance: null };

/** The browser's built-in speechSynthesis: the default voice and the fallback for any other. */
export const browserVoice: VoiceProvider = {
  speak(text, { signal }) {
    return new Promise((resolve, reject) => {
      const synth = getSynth();
      if (!synth || signal.aborted) {
        resolve();
        return;
      }
      const chunks = speechChunks(text);
      let index = 0;
      let settled = false;
      let quietChecks = 0;
      const finish = (error?: Error) => {
        if (settled) return;
        settled = true;
        clearInterval(watchdog);
        signal.removeEventListener("abort", onAbort);
        held.utterance = null;
        if (error) reject(error);
        else resolve();
      };
      const onAbort = () => {
        synth.cancel();
        finish();
      };
      const speakNext = () => {
        if (settled) return;
        const chunk = chunks[index++];
        if (chunk === undefined) return finish();
        const utterance = new SpeechSynthesisUtterance(chunk);
        utterance.onend = speakNext;
        utterance.onerror = (event) => {
          const error = (event as SpeechSynthesisErrorEvent | undefined)?.error;
          if (error === undefined || error === "interrupted" || error === "canceled") finish();
          else finish(new Error(`Speech failed: ${error}`));
        };
        held.utterance = utterance;
        quietChecks = 0;
        synth.speak(utterance);
      };
      // A dropped end event, or a voice that never starts (Safari outside a click), must not leave
      // the button stuck on "Stop reading". Browsers without `speaking` skip the check.
      const watchdog = setInterval(() => {
        if (typeof synth.speaking !== "boolean") return;
        if (synth.speaking || synth.pending) quietChecks = 0;
        else if (++quietChecks >= WATCHDOG_QUIET_CHECKS) finish();
      }, WATCHDOG_MS);
      signal.addEventListener("abort", onAbort, { once: true });
      synth.cancel();
      // Called before any await, inside the click, so Safari treats it as user-initiated.
      speakNext();
    });
  },
};

let voice: VoiceProvider = browserVoice;

/** Swaps the voice, such as a Zof-synthesized one; `null` goes back to the browser voice. */
export function setVoiceProvider(provider: VoiceProvider | null): void {
  stopReadAloud();
  voice = provider ?? browserVoice;
}

// One controller for the page, so starting any reader silences the one before it.
let speakingId: string | null = null;
let current: AbortController | null = null;
const listeners = new Set<() => void>();

function setSpeakingId(id: string | null): void {
  if (speakingId === id) return;
  speakingId = id;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function getSpeakingId(): string | null {
  return speakingId;
}

async function speakWithFallback(provider: VoiceProvider, text: string, signal: AbortSignal) {
  try {
    await provider.speak(text, { signal });
  } catch {
    // A failed custom voice falls back to the browser's; the browser's own failure just ends.
    if (signal.aborted || provider === browserVoice) return;
    await browserVoice.speak(text, { signal }).catch(() => undefined);
  }
}

let watchingVisibility = false;

// A hidden tab keeps talking in most browsers; reading aloud is for the page in front of you.
function stopWhenHidden(): void {
  if (watchingVisibility || typeof document === "undefined") return;
  watchingVisibility = true;
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") stopReadAloud();
  });
}

export function speakAloud(id: string, text: string): void {
  if (!text.trim()) return;
  stopWhenHidden();
  current?.abort();
  const own = new AbortController();
  current = own;
  setSpeakingId(id);
  void speakWithFallback(voice, text, own.signal).finally(() => {
    // A reader that was replaced may finish later; only the current one resets the state.
    if (current !== own) return;
    current = null;
    setSpeakingId(null);
  });
}

export function stopReadAloud(): void {
  const reader = current;
  current = null;
  setSpeakingId(null);
  reader?.abort();
}

export function useReadAloud(): {
  supported: boolean;
  speakingId: string | null;
  speak: (id: string, text: string) => void;
  stop: () => void;
} {
  const id = useSyncExternalStore(subscribe, getSpeakingId, getSpeakingId);
  const [supported, setSupported] = useState(hasVoices);
  useEffect(() => {
    const synth = getSynth();
    // Chrome and Safari load voices after the page, so support is decided on voiceschanged too.
    const update = () => setSupported(hasVoices());
    update();
    if (typeof synth?.addEventListener !== "function") return;
    synth.addEventListener("voiceschanged", update);
    return () => synth.removeEventListener("voiceschanged", update);
  }, []);
  return { supported, speakingId: id, speak: speakAloud, stop: stopReadAloud };
}
