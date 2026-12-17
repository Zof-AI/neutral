import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ThirdEyeNudge } from "./ThirdEyeNudge";

afterEach(cleanup);

it("shows Zip pointing at the suggestion, as decoration", () => {
  const { container } = render(<ThirdEyeNudge onDismiss={() => undefined} />);
  const zip = container.querySelector("[data-zip-scene='connect']");
  expect(zip).toHaveAttribute("aria-hidden", "true");
  expect(container.querySelector("svg[data-mascot='zof']")).toBeNull();
});
