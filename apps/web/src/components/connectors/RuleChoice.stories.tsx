import type { Meta, StoryObj } from "@storybook/react-vite";
import { RuleChoice } from "./RuleChoice";

const meta = {
  title: "Components/Connectors/RuleChoice",
  component: RuleChoice,
  args: { label: "Search code", value: "ask", onChange: () => {} },
} satisfies Meta<typeof RuleChoice>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Row: Story = {};
export const Blocked: Story = { args: { value: "block" } };
export const MixedGroup: Story = { args: { value: null, askLabel: "Ask first" } };
export const MemberStricterOnly: Story = { args: { value: "block", limit: "ask" } };
