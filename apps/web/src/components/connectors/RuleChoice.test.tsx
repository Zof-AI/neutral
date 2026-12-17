import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { RuleChoice } from "./RuleChoice";

it("marks the current rule and reports a different one", async () => {
  const onChange = vi.fn();
  render(<RuleChoice label="Search code" value="ask" onChange={onChange} />);
  expect(screen.getByRole("radiogroup", { name: "Search code" })).toBeVisible();
  expect(screen.getByRole("radio", { name: "Ask" })).toBeChecked();
  await userEvent.click(screen.getByRole("radio", { name: "Ask" }));
  expect(onChange).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("radio", { name: "Block" }));
  expect(onChange).toHaveBeenCalledWith("block");
});

it("moves focus with the arrows without changing the rule", async () => {
  const onChange = vi.fn();
  render(<RuleChoice label="Search code" value="allow" onChange={onChange} />);
  await userEvent.tab();
  expect(screen.getByRole("radio", { name: "Allow" })).toHaveFocus();
  await userEvent.keyboard("{ArrowLeft}");
  expect(screen.getByRole("radio", { name: "Block" })).toHaveFocus();
  expect(onChange).not.toHaveBeenCalled();
  await userEvent.keyboard("{Enter}");
  expect(onChange).toHaveBeenCalledWith("block");
});

it("checks nothing for a group whose tools differ", () => {
  render(<RuleChoice label="Can look" value={null} askLabel="Ask first" onChange={vi.fn()} />);
  for (const radio of screen.getAllByRole("radio")) expect(radio).not.toBeChecked();
  expect(screen.getByRole("radio", { name: "Ask first" })).toBeVisible();
});

it("shows but refuses choices looser than the limit, and skips them with the arrows", async () => {
  const onChange = vi.fn();
  render(<RuleChoice label="Search code" value="block" limit="ask" onChange={onChange} />);
  expect(screen.getByRole("radio", { name: "Allow" })).toBeDisabled();
  await userEvent.tab();
  await userEvent.keyboard("{ArrowRight}");
  expect(screen.getByRole("radio", { name: "Ask" })).toHaveFocus();
  await userEvent.keyboard("{Enter}");
  expect(onChange).toHaveBeenCalledWith("ask");
});
