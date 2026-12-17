import type { Meta, StoryObj } from "@storybook/react-vite";
import { ZofEyes } from "./ZofEyes";

const meta = {
  title: "Components/Branding/ZofEyes",
  component: ZofEyes,
  tags: ["visual-snapshot"],
  decorators: [
    (Story) => (
      <div className="flex min-h-40 w-[320px] items-center justify-center rounded-xl border bg-background">
        <Story />
      </div>
    ),
  ],
} satisfies Meta<typeof ZofEyes>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = { args: { className: "h-20 w-auto" } };
