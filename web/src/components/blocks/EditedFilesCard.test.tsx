import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { EditedFilesCard } from "./EditedFilesCard";

afterEach(cleanup);

const file = (path: string) => ({ path, added: 1, removed: 0 });

it("names the one file it edited", () => {
  render(<EditedFilesCard files={[file("web/index.html")]} onView={vi.fn()} />);
  expect(screen.getByRole("group", { name: "Edited index.html" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /more file/ })).toBeNull();
});

it("shows three files until asked for the rest", () => {
  const paths = ["a.ts", "b.ts", "c.ts", "d.ts", "e.ts"];
  render(<EditedFilesCard files={paths.map(file)} onView={vi.fn()} />);
  expect(screen.getAllByRole("listitem")).toHaveLength(3);
  const more = screen.getByRole("button", { name: "Show 2 more files" });
  expect(more).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(more);
  expect(screen.getAllByRole("listitem")).toHaveLength(5);
  fireEvent.click(screen.getByRole("button", { name: "Show fewer files" }));
  expect(screen.getAllByRole("listitem")).toHaveLength(3);
});
