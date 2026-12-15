import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { stopReadAloud } from "@/lib/readAloud";
import { ReadAloudButton } from "./ReadAloudButton";

class FakeUtterance {
  onend: (() => void) | null = null;
  onerror: (() => void) | null = null;
  text: string;
  constructor(text: string) {
    this.text = text;
  }
}

function installSpeech(voices: unknown[] = [{ name: "Voice" }]) {
  const synth = Object.assign(new EventTarget(), {
    speak: vi.fn(),
    cancel: vi.fn(),
    getVoices: vi.fn(() => voices),
  });
  vi.stubGlobal("speechSynthesis", synth);
  vi.stubGlobal("SpeechSynthesisUtterance", FakeUtterance);
  return synth;
}

let synth: ReturnType<typeof installSpeech>;

beforeEach(() => {
  synth = installSpeech();
});

afterEach(() => {
  act(() => stopReadAloud());
  cleanup();
  vi.unstubAllGlobals();
});

it("toggles its name and aria-pressed, and a second click cancels", () => {
  render(<ReadAloudButton id="a" text="Hello there" />);
  const button = screen.getByRole("button", { name: "Read aloud" });
  expect(button).toHaveAttribute("aria-pressed", "false");
  fireEvent.click(button);
  expect(synth.speak).toHaveBeenCalledTimes(1);
  expect((synth.speak.mock.calls[0]![0] as FakeUtterance).text).toBe("Hello there");
  const stop = screen.getByRole("button", { name: "Stop reading" });
  expect(stop).toHaveAttribute("aria-pressed", "true");
  synth.cancel.mockClear();
  fireEvent.click(stop);
  expect(synth.cancel).toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Read aloud" })).toHaveAttribute(
    "aria-pressed",
    "false",
  );
});

it("plays one voice at a time across buttons", async () => {
  render(
    <>
      <ReadAloudButton id="a" text="First" />
      <ReadAloudButton id="b" text="Second" />
    </>,
  );
  const [first, second] = screen.getAllByRole("button", { name: "Read aloud" });
  fireEvent.click(first!);
  synth.cancel.mockClear();
  fireEvent.click(second!);
  expect(synth.cancel).toHaveBeenCalled();
  expect(first).toHaveAttribute("aria-pressed", "false");
  expect(second).toHaveAttribute("aria-pressed", "true");
  // The cancelled utterance ending late must not reset the new reader.
  await act(async () => (synth.speak.mock.calls[0]![0] as FakeUtterance).onerror?.());
  expect(second).toHaveAttribute("aria-pressed", "true");
  await act(async () => (synth.speak.mock.calls[1]![0] as FakeUtterance).onend?.());
  expect(second).toHaveAttribute("aria-pressed", "false");
});

it("reads lazily computed text at click time", () => {
  const text = vi.fn(() => "Computed");
  render(<ReadAloudButton id="a" text={text} />);
  expect(text).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Read aloud" }));
  expect((synth.speak.mock.calls[0]![0] as FakeUtterance).text).toBe("Computed");
});

it("cancels speech when a speaking button unmounts", () => {
  const { unmount } = render(<ReadAloudButton id="a" text="Hello" />);
  fireEvent.click(screen.getByRole("button", { name: "Read aloud" }));
  synth.cancel.mockClear();
  unmount();
  expect(synth.cancel).toHaveBeenCalled();
});

it("leaves another reader alone when a silent button unmounts", () => {
  const { rerender } = render(
    <>
      <ReadAloudButton id="a" text="Hello" />
      <ReadAloudButton id="b" text="Other" />
    </>,
  );
  fireEvent.click(screen.getAllByRole("button", { name: "Read aloud" })[0]!);
  synth.cancel.mockClear();
  rerender(<ReadAloudButton id="a" text="Hello" />);
  expect(synth.cancel).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Stop reading" })).toBeInTheDocument();
});

it("never plays on its own", () => {
  render(<ReadAloudButton id="a" text="Hello" />);
  expect(synth.speak).not.toHaveBeenCalled();
});

it("appears only after voiceschanged brings voices", () => {
  const voices: unknown[] = [];
  synth = installSpeech(voices);
  render(<ReadAloudButton id="a" text="Hello" />);
  expect(screen.queryByRole("button")).toBeNull();
  voices.push({ name: "Late voice" });
  act(() => {
    synth.dispatchEvent(new Event("voiceschanged"));
  });
  expect(screen.getByRole("button", { name: "Read aloud" })).toBeInTheDocument();
});

it("is hidden and does not throw without speech support", () => {
  vi.stubGlobal("speechSynthesis", undefined);
  expect(() => render(<ReadAloudButton id="a" text="Hello" />)).not.toThrow();
  expect(screen.queryByRole("button")).toBeNull();
});

it("stays visible on touch: no hover-only classes", () => {
  render(<ReadAloudButton id="a" text="Hello" />);
  const button = screen.getByRole("button", { name: "Read aloud" });
  expect(button.className).not.toMatch(/opacity-0|group-hover:/);
});
