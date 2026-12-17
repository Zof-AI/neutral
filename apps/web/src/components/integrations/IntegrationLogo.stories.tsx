import type { Meta, StoryObj } from "@storybook/react-vite";
import { IntegrationLogo } from "./IntegrationLogo";

const meta = {
  title: "Components/Integrations/IntegrationLogo",
  component: IntegrationLogo,
  args: { templateId: "slack", title: "Slack" },
} satisfies Meta<typeof IntegrationLogo>;

export default meta;
type Story = StoryObj<typeof meta>;

const APPS = ["atlassian", "github", "linear", "notion", "sentry", "slack"];

/** Every brand at each size; switch the theme to check the marks that turn white. */
export const AllBrands: Story = {
  render: () => (
    <div className="space-y-3">
      {(["sm", "md", "lg"] as const).map((size) => (
        <div key={size} className="flex items-center gap-3">
          {APPS.map((id) => (
            <IntegrationLogo key={id} templateId={id} title={id} size={size} />
          ))}
        </div>
      ))}
    </div>
  ),
};

export const LetterFallback: Story = { args: { templateId: null, title: "Team notes" } };
