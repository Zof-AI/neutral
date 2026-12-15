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

it("falls back to the title's first letter for an unknown or missing template", () => {
  for (const templateId of ["unknown", null, "constructor"]) {
    const { container, unmount } = render(
      <IntegrationLogo templateId={templateId} title="weather" />,
    );
    expect(container.querySelector('[data-integration-logo="letter"]')).toHaveTextContent("W");
    unmount();
  }
});
