import type { Meta, StoryObj } from "@storybook/react-vite";
import type { ReactNode } from "react";
import { ThirdEyeInviteCard } from "./ThirdEyeInviteCard";
import { ThirdEyeNudge } from "./ThirdEyeNudge";

function Surface({ dark, children }: { dark: boolean; children: ReactNode }) {
  return (
    <div className={dark ? "dark" : undefined}>
      <div className="w-[480px] rounded-xl bg-background p-6 text-foreground">{children}</div>
    </div>
  );
}

const meta = {
  title: "Components/Zof/ThirdEye",
  component: ThirdEyeInviteCard,
  tags: ["visual-snapshot"],
  args: { variant: "connect", collapsed: false, onNotNow: () => {}, onSendAnyway: () => {} },
} satisfies Meta<typeof ThirdEyeInviteCard>;

export default meta;
type Story = StoryObj<typeof meta>;

const card =
  (dark: boolean): Story["render"] =>
  (args) => (
    <Surface dark={dark}>
      <ThirdEyeInviteCard {...args} />
    </Surface>
  );

export const ConnectLight: Story = { args: { variant: "connect" }, render: card(false) };
export const ConnectDark: Story = { args: { variant: "connect" }, render: card(true) };
export const MemberLight: Story = { args: { variant: "member" }, render: card(false) };
export const MemberDark: Story = { args: { variant: "member" }, render: card(true) };
export const ServerLight: Story = { args: { variant: "server" }, render: card(false) };
export const ServerDark: Story = { args: { variant: "server" }, render: card(true) };
export const NotNowLight: Story = { args: { collapsed: true }, render: card(false) };
export const NotNowDark: Story = { args: { collapsed: true }, render: card(true) };

const nudge =
  (dark: boolean): Story["render"] =>
  () => (
    <Surface dark={dark}>
      <p className="mb-2.5 text-sm">
        Added <code>multiply(a, b)</code> to calc.py. No other files were touched.
      </p>
      <ThirdEyeNudge onDismiss={() => {}} />
    </Surface>
  );

export const NudgeLight: Story = { render: nudge(false) };
export const NudgeDark: Story = { render: nudge(true) };
