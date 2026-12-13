import type { Meta, StoryObj } from "@storybook/react-vite";
import { notesTemplate } from "@/test/connectorsTestServer";
import { AddConnectorDialog } from "./AddConnectorDialog";

const meta = {
  title: "Components/Connectors/AddConnectorDialog",
  component: AddConnectorDialog,
  args: {
    open: true,
    templates: [
      notesTemplate,
      { ...notesTemplate, id: "issues", title: "Issues", verified: "sign_in" as const },
    ],
    onOpenChange: () => {},
    onAdded: async () => {},
  },
} satisfies Meta<typeof AddConnectorDialog>;

export default meta;
type Story = StoryObj<typeof meta>;

export const ReadyMadeAndUrl: Story = {};

export const NoReadyMade: Story = { args: { templates: [] } };
