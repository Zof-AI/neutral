import { act, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentType } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ChunkLoadErrorBoundary } from "./ChunkLoadErrorBoundary";
import { latePart, useIdlePreload } from "./latePart";

interface PanelProps {
  label: string;
  onClose?: () => void;
}
const Panel = ({ label }: PanelProps) => <p>Panel {label}</p>;
const chunkError = new TypeError("Failed to fetch dynamically imported module: /assets/old.js");
const reload = vi.fn();

beforeEach(() => {
  reload.mockReset();
  vi.stubGlobal("location", { reload });
  vi.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const loads = () => vi.fn<() => Promise<ComponentType<PanelProps>>>().mockResolvedValue(Panel);

it("shows the loading state inside its frame, then the part with its props", async () => {
  const Late = latePart(loads(), {
    name: "the panel",
    frame: (content, { label }) => <section aria-label={`Frame ${label}`}>{content}</section>,
  });
  render(<Late label="one" />);
  expect(screen.getByRole("region", { name: "Frame one" })).toContainElement(
    screen.getByLabelText("Loading"),
  );
  expect(await screen.findByText("Panel one")).toBeInTheDocument();
  expect(screen.queryByRole("region")).toBeNull();
});

it("shows at once after a preload, loading only once", async () => {
  const load = loads();
  const Late = latePart(load, { name: "the panel" });
  await Promise.all([Late.preload(), Late.preload()]);
  render(<Late label="one" />);
  expect(screen.getByText("Panel one")).toBeInTheDocument();
  expect(load).toHaveBeenCalledOnce();
});

it("keeps a failed load to itself and loads the part on Try again", async () => {
  const load = loads().mockRejectedValueOnce(chunkError);
  const onFailed = vi.fn();
  const Late = latePart(load, { name: "the panel", onFailed });
  render(
    <ChunkLoadErrorBoundary>
      <input aria-label="Draft" defaultValue="unsent" />
      <Late label="one" />
    </ChunkLoadErrorBoundary>,
  );
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the panel.");
  expect(onFailed).toHaveBeenCalledExactlyOnceWith({ label: "one" });
  // The rest of the page, and what was typed in it, stays.
  expect(screen.getByLabelText("Draft")).toHaveValue("unsent");
  expect(reload).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByText("Panel one")).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("offers a page refresh, and Close for a part that opens over something else", async () => {
  const onClose = vi.fn();
  const Late = latePart(loads().mockRejectedValue(chunkError), {
    name: "the panel",
    onClose: (props) => props.onClose!,
  });
  render(<Late label="one" onClose={onClose} />);
  fireEvent.click(await screen.findByRole("button", { name: "Refresh page" }));
  expect(reload).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(onClose).toHaveBeenCalledOnce();
});

it("tries again when opened anew after a failed preload", async () => {
  const load = loads().mockRejectedValueOnce(chunkError);
  const Late = latePart(load, { name: "the panel" });
  await act(() => Late.preload());
  render(<Late label="one" />);
  expect(await screen.findByText("Panel one")).toBeInTheDocument();
  expect(load).toHaveBeenCalledTimes(2);
});

it("preloads while idle only once it may be needed, and not for people saving data", async () => {
  const preload = vi.fn(async () => {});
  function Page({ soon }: { soon: boolean }) {
    useIdlePreload(preload, soon);
    return null;
  }
  const { rerender } = render(<Page soon={false} />);
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(preload).not.toHaveBeenCalled();
  rerender(<Page soon />);
  await vi.waitFor(() => expect(preload).toHaveBeenCalledOnce());

  vi.stubGlobal("navigator", { ...navigator, connection: { saveData: true } });
  render(<Page soon />);
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(preload).toHaveBeenCalledOnce();
});
