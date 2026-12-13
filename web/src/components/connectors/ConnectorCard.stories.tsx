import type { Meta, StoryObj } from "@storybook/react-vite";
import { tracker } from "@/test/connectorsTestServer";
import { ConnectorCard } from "./ConnectorCard";

const meta = {
  title: "Components/Connectors/ConnectorCard",
  component: ConnectorCard,
  args: {
    connector: tracker,
    isAdmin: true,
    connected: true,
    navigate: () => {},
    onChanged: async () => {},
  },
} satisfies Meta<typeof ConnectorCard>;

export default meta;
type Story = StoryObj<typeof meta>;

export const AdminWithError: Story = {};

export const MemberNotConnected: Story = {
  args: { isAdmin: false, connected: false, connector: { ...tracker, url_query_set: undefined } },
};

export const StaleWithMissingRule: Story = {
  args: {
    connector: {
      ...tracker,
      health: { ...tracker.health, status: "unknown", tools_stale: true },
      tools: tracker.tools.map((tool) => ({ ...tool, workspace_rule: null })),
    },
  },
};

export const KeyConnector: Story = {
  args: { isAdmin: false, connected: false, connector: { ...tracker, sign_in: "bearer" } },
};
