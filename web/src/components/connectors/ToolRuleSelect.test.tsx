import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ToolRuleSelect } from "./ToolRuleSelect";

it("shows a missing rule as a prompt, never as a chosen rule", () => {
  render(
    <ToolRuleSelect
      label="Workspace rule for search"
      field="workspaceRule"
      value={null}
      placeholder="No rule; set one"
      onChange={vi.fn()}
    />,
  );
  const select = screen.getByLabelText("Workspace rule for search");
  expect(select).toHaveValue("");
  expect(within(select).getByRole("option", { name: "No rule; set one" })).toBeDisabled();
});

it("ignores a rule the caller may not pick", () => {
  const onChange = vi.fn();
  render(
    <ToolRuleSelect
      label="My rule for search"
      field="myRule"
      value={null}
      placeholder="Workspace rule (ask)"
      allowed={(rule) => rule !== "allow"}
      onChange={onChange}
    />,
  );
  const select = screen.getByLabelText("My rule for search");
  fireEvent.change(select, { target: { value: "allow" } });
  expect(onChange).not.toHaveBeenCalled();
  fireEvent.change(select, { target: { value: "block" } });
  expect(onChange).toHaveBeenCalledWith("block");
});
