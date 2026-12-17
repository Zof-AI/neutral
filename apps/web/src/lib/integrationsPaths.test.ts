import { expect, it } from "vitest";
import { integrationsPath, serviceSettingsPath } from "./integrationsPaths";

it("names the tab, and the open item when there is one", () => {
  expect(integrationsPath("accounts")).toBe("/settings/integrations?tab=accounts");
  expect(integrationsPath("mcp", "team docs")).toBe(
    "/settings/integrations?tab=mcp&item=team+docs",
  );
});

it("sends a Databricks service to Accounts and any other to its MCP server details", () => {
  expect(serviceSettingsPath({ id: "lakehouse", auth: "databricks" })).toBe(
    "/settings/integrations?tab=accounts",
  );
  expect(serviceSettingsPath({ id: "wiki", auth: "bearer" })).toBe(
    "/settings/integrations?tab=mcp&item=wiki",
  );
});
