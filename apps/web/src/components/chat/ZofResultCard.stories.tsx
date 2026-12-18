import type { Meta, StoryObj } from "@storybook/react-vite";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ZofCheck } from "@/lib/zofVerification";
import { ZofCheckScope, ZofReceiptLink } from "./ZofCheckAction";
import { ZofResultCard } from "./ZofResultCard";

const queryClient = new QueryClient();

const base: ZofCheck = {
  source_item_id: "posted-id",
  repo: "example-org/payments",
  commit: "3f9c2a1d8e7b6c5a4f3e2d1c0b9a8f7e6d5c4b3a",
  run_id: "run-7c1e4a",
  status: "running",
};

const link = (
  <ZofReceiptLink itemId={base.source_item_id}>View verification receipt</ZofReceiptLink>
);

const meta = {
  title: "Components/Chat/ZofResultCard",
  component: ZofResultCard,
  decorators: [
    (Story) => (
      <QueryClientProvider client={queryClient}>
        <ZofCheckScope sessionId="story" enabled canStart={false}>
          <Story />
        </ZofCheckScope>
      </QueryClientProvider>
    ),
  ],
  args: { check: base, receiptLink: link },
} satisfies Meta<typeof ZofResultCard>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Running: Story = {
  args: { startedAt: Date.now() - 12_000 },
};

export const Passed: Story = {
  args: {
    check: {
      ...base,
      status: "passed",
      reason: "The retry reused the original charge.",
      order_id: "order-1042",
      ledger_entries: [{ charge_id: "LED-001", amount_cents: 2500, currency: "USD" }],
      ledger_charges: 1,
      duplicate_charges: 0,
    },
  },
};

export const FailedWithTwoCharges: Story = {
  args: {
    check: {
      ...base,
      status: "failed",
      reason: "The retry charged the card a second time.",
      order_id: "order-1042",
      ledger_entries: [
        { charge_id: "LED-001", amount_cents: 2500, currency: "USD" },
        { charge_id: "LED-002", amount_cents: 2500, currency: "USD" },
      ],
      ledger_charges: 2,
      duplicate_charges: 1,
    },
  },
};

export const InconclusiveWithoutLedger: Story = {
  args: {
    check: { ...base, status: "inconclusive", reason: "Evidence unavailable." },
  },
};

export const LongRepoNameAt390: Story = {
  args: {
    check: {
      ...base,
      status: "passed",
      repo: "example-organisation-with-a-long-name/payments-service-retry-handling-monorepo",
      reason: "The retry reused the original charge.",
    },
  },
  decorators: [
    (Story) => (
      <div className="w-[390px] max-w-full">
        <Story />
      </div>
    ),
  ],
};
