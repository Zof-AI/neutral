import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import { IntegrationLogo, integrationLogo } from "./IntegrationLogo";

it.each(["atlassian", "github", "linear", "notion", "sentry", "slack"])(
  "draws the %s mark for its template",
  (id) => {
    const { container } = render(<IntegrationLogo templateId={id} title="App" />);
    expect(container.querySelector(`[data-integration-logo="${id}"]`)).not.toBeNull();
    expect(integrationLogo(id)).toBeTruthy();
  },
);

it.each(["github", "notion", "sentry"])("swaps the dark %s mark for its white one", (id) => {
  const { container } = render(<IntegrationLogo templateId={id} title="App" />);
  const [light, dark] = container.querySelectorAll("img");
  expect(light).toHaveClass("dark:hidden");
  expect(dark).toHaveClass("hidden", "dark:block");
  expect(dark!.getAttribute("src")).not.toBe(light!.getAttribute("src"));
});

it.each(["atlassian", "linear", "slack"])("shows one %s mark in both themes", (id) => {
  const { container } = render(<IntegrationLogo templateId={id} title="App" />);
  expect(container.querySelectorAll("img")).toHaveLength(1);
  expect(container.querySelector("img")).not.toHaveClass("dark:hidden");
});

it("falls back to the title's first letter for an unknown or missing template", () => {
  for (const templateId of ["unknown", null, "constructor"]) {
    const { container, unmount } = render(
      <IntegrationLogo templateId={templateId} title="weather" />,
    );
    expect(container.querySelector('[data-integration-logo="letter"]')).toHaveTextContent("W");
    unmount();
  }
});
