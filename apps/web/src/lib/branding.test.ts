import { describe, expect, it } from "vitest";

import { DEFAULT_APP_NAME } from "./branding";

describe("DEFAULT_APP_NAME", () => {
  it("names the product Zof Neutral when the operator sets no branding", () => {
    expect(DEFAULT_APP_NAME).toBe("Zof Neutral");
  });
});
