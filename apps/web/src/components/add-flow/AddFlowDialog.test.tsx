import { useState } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import {
  AddFlowDialog,
  AddFlowField,
  type AddFlowDone,
  type AddFlowSummary,
} from "./AddFlowDialog";

const FOUND: AddFlowSummary = {
  heading: "Example server",
  facts: [{ label: "Sign-in", value: "None needed" }],
  groups: [
    { label: "Read-only", items: [{ name: "search", tag: "Ask" }] },
    { label: "Makes changes", items: [{ name: "drop", detail: "Drop a table", tag: "Block" }] },
  ],
};

function Harness({
  check = vi.fn(async () => FOUND),
  onAdd = vi.fn(async (): Promise<AddFlowDone | void> => {}),
  onOpenChange = vi.fn(),
}: {
  check?: () => Promise<AddFlowSummary>;
  onAdd?: () => Promise<AddFlowDone | void>;
  onOpenChange?: (open: boolean) => void;
}) {
  const [address, setAddress] = useState("");
  const error = address.startsWith("https://") ? undefined : "Use a full address.";
  return (
    <AddFlowDialog
      open
      onOpenChange={onOpenChange}
      title="Add thing"
      help="Test it, then add it."
      valid={!error}
      values={address}
      check={check}
      onAdd={onAdd}
      errorText={(e) => (e instanceof Error ? e.message : "Failed")}
    >
      <AddFlowField label="Address" error={error}>
        {(field) => (
          <input {...field} value={address} onChange={(e) => setAddress(e.target.value)} />
        )}
      </AddFlowField>
    </AddFlowDialog>
  );
}

const addButton = () => screen.getByRole("button", { name: "Add" });

it("opens with its title, help and the first field focused", () => {
  render(<Harness />);
  expect(screen.getByRole("dialog", { name: "Add thing" })).toBeVisible();
  expect(screen.getByText("Test it, then add it.")).toBeVisible();
  expect(screen.getByLabelText("Address")).toHaveFocus();
});

it("shows a field's message once the user tries to go on, and never tests invalid values", async () => {
  const check = vi.fn(async () => FOUND);
  render(<Harness check={check} />);
  expect(screen.queryByText("Use a full address.")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  expect(screen.getByText("Use a full address.")).toBeVisible();
  expect(screen.getByLabelText("Address")).toHaveAttribute("aria-invalid", "true");
  expect(check).not.toHaveBeenCalled();
  expect(addButton()).toBeDisabled();
});

it("keeps Add disabled until a test passes, then shows what was found", async () => {
  render(<Harness />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  expect(addButton()).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  const found = await screen.findByRole("region", { name: "What was found" });
  expect(found).toHaveTextContent("Example server");
  expect(found).toHaveTextContent("Read-only · 1");
  expect(found).toHaveTextContent("Makes changes · 1");
  expect(found).toHaveTextContent("Drop a table");
  expect(addButton()).toBeEnabled();
});

it("shows Testing… while the test runs", async () => {
  let finish: (value: AddFlowSummary) => void = () => {};
  const check = () =>
    new Promise<AddFlowSummary>((resolve) => {
      finish = resolve;
    });
  render(<Harness check={check} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  expect(screen.getByText("Testing…", { selector: "p" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Testing…" })).toBeDisabled();
  finish(FOUND);
  expect(await screen.findByText("Example server")).toBeVisible();
});

it("explains a failed test and keeps Add disabled", async () => {
  const check = vi.fn(async (): Promise<AddFlowSummary> => {
    throw new Error("The server could not be reached.");
  });
  render(<Harness check={check} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("The server could not be reached.");
  expect(addButton()).toBeDisabled();
});

it("forgets a passed test once a field changes", async () => {
  render(<Harness />);
  const field = screen.getByLabelText("Address");
  await userEvent.type(field, "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  await screen.findByText("Example server");
  await userEvent.type(field, "/other");
  expect(screen.queryByText("Example server")).toBeNull();
  expect(addButton()).toBeDisabled();
});

it("adds and closes", async () => {
  const onAdd = vi.fn(async () => {});
  const onOpenChange = vi.fn();
  render(<Harness onAdd={onAdd} onOpenChange={onOpenChange} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  await screen.findByText("Example server");
  await userEvent.click(addButton());
  await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  expect(onAdd).toHaveBeenCalledTimes(1);
});

it("explains a failed save and stays open", async () => {
  const onAdd = vi.fn(async () => {
    throw new Error("That name is in use.");
  });
  const onOpenChange = vi.fn();
  render(<Harness onAdd={onAdd} onOpenChange={onOpenChange} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  await screen.findByText("Example server");
  await userEvent.click(addButton());
  expect(await screen.findByRole("alert")).toHaveTextContent("That name is in use.");
  expect(onOpenChange).not.toHaveBeenCalled();
  expect(addButton()).toBeEnabled();
});

it("shows the next step Add hands back, and runs its action", async () => {
  const run = vi.fn(async () => {});
  const onAdd = vi.fn(async () => ({
    message: "Added. Sign in next.",
    action: { label: "Connect", run },
  }));
  render(<Harness onAdd={onAdd} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  await screen.findByText("Example server");
  await userEvent.click(addButton());
  expect(await screen.findByRole("status")).toHaveTextContent("Added. Sign in next.");
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));
  expect(run).toHaveBeenCalledTimes(1);
});

it("runs Test on Enter, then Add on the next Enter", async () => {
  const check = vi.fn(async () => FOUND);
  const onAdd = vi.fn(async () => {});
  render(<Harness check={check} onAdd={onAdd} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com{Enter}");
  await screen.findByText("Example server");
  expect(check).toHaveBeenCalledTimes(1);
  expect(onAdd).not.toHaveBeenCalled();
  await userEvent.type(screen.getByLabelText("Address"), "{Enter}");
  await waitFor(() => expect(onAdd).toHaveBeenCalledTimes(1));
});

it("closes on Escape and on Cancel", async () => {
  const onOpenChange = vi.fn();
  render(<Harness onOpenChange={onOpenChange} />);
  await userEvent.keyboard("{Escape}");
  expect(onOpenChange).toHaveBeenLastCalledWith(false);
  onOpenChange.mockClear();
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(onOpenChange).toHaveBeenLastCalledWith(false);
});

it("adds with no test step when the flow has nothing to test", async () => {
  const onAdd = vi.fn(async () => {});
  render(
    <AddFlowDialog
      open
      onOpenChange={vi.fn()}
      title="Add app"
      help="Ready to add."
      summary={FOUND}
      onAdd={onAdd}
      errorText={() => "Failed"}
    />,
  );
  expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
  expect(screen.getByText("Example server")).toBeVisible();
  await userEvent.click(addButton());
  expect(onAdd).toHaveBeenCalledTimes(1);
});

it("makes Add the main button once a test passes, with Test secondary", async () => {
  render(<Harness />);
  const test = () => screen.getByRole("button", { name: "Test" });
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  expect(test()).toHaveAttribute("data-variant", "default");
  expect(addButton()).not.toHaveAttribute("data-variant", "default");
  await userEvent.click(test());
  await screen.findByRole("region", { name: "What was found" });
  expect(addButton()).toHaveAttribute("data-variant", "default");
  expect(test()).toHaveAttribute("data-variant", "outline");
});

it("forgets the earlier passed result when a new test starts", async () => {
  const check = vi
    .fn<() => Promise<AddFlowSummary>>()
    .mockResolvedValueOnce(FOUND)
    .mockRejectedValueOnce(new Error("Server went away"));
  render(<Harness check={check} />);
  await userEvent.type(screen.getByLabelText("Address"), "https://example.com");
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  await waitFor(() => expect(addButton()).toBeEnabled());
  await userEvent.click(screen.getByRole("button", { name: "Test" }));
  expect(await screen.findByText("Server went away")).toBeVisible();
  expect(addButton()).toBeDisabled();
  expect(screen.queryByRole("region", { name: "What was found" })).toBeNull();
});
