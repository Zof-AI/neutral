import type { Meta, StoryObj } from "@storybook/react-vite";
import { ToolRuleSelect } from "./ToolRuleSelect";

const meta = {
  title: "Components/Connectors/ToolRuleSelect",
  component: ToolRuleSelect,
  args: {
    label: "Workspace rule for close_ticket",
    field: "workspaceRule",
    value: "ask",
    placeholder: "No rule; set one",
    onChange: () => {},
  },
} satisfies Meta<typeof ToolRuleSelect>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Admin: Story = {};

export const NoRule: Story = { args: { value: null } };

export const MemberStricterOnly: Story = {
  args: {
    label: "My rule for close_ticket",
    field: "myRule",
    value: null,
    placeholder: "Workspace rule (ask)",
    allowed: (rule) => rule !== "allow",
  },
};
