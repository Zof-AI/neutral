import type { AnyBlock } from "@/lib/blocks";
import type { SandboxStatus } from "@/lib/types";

/**
 * Copy for each in-flight managed-sandbox launch stage, in pipeline
 * order: provisioning → cloning (repo workspaces only) → starting →
 * connecting. `starting` is the in-sandbox host booting and dialing
 * back to the server (so it reads "Connecting host"); `connecting` is
 * the agent runner being launched on that host (so it reads "Starting
 * agent"). Terminal stages are absent on purpose — `ready` clears the
 * launch state and `failed` renders its own error copy.
 */
export const SANDBOX_STAGE_LABELS: Record<string, string | undefined> = {
  provisioning: "Provisioning sandbox",
  // Still provisioning; `SandboxActionBanner` says what the user needs to do.
  action_required: "Provisioning sandbox",
  cloning: "Cloning repository",
  starting: "Connecting host",
  connecting: "Starting agent",
};

/** A launch that failed or waits on the user is no longer making progress. */
export function isSandboxLaunchStopped(launch: SandboxStatus | null): boolean {
  return launch?.stage === "failed" || launch?.stage === "action_required";
}

/** What the server says when a session needs a sandbox and every one is in use. */
export const SANDBOXES_BUSY_MESSAGE = "All sandboxes are busy. Try again when one frees up.";

/** Whether the transcript's latest error already shows this launch failure. */
export function transcriptShowsSandboxFailure(
  blocks: readonly AnyBlock[],
  status: SandboxStatus | null,
): boolean {
  if (status?.stage !== "failed" || !status.error) return false;
  return blocks.findLast((block) => block.type === "error")?.message === status.error;
}
