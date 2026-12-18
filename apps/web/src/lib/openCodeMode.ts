import { WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { OPENCODE_NATIVE_MODES } from "@/lib/nativeHarnessModes";

/** Conversation-label key the server writes for the mode a session runs in. */
export const OPENCODE_NATIVE_MODE_LABEL_KEY = "zof_neutral.opencode_native.permission_mode";

type LabelSource = { labels?: Record<string, string | null> | null } | null | undefined;

export function isOpenCodeNativeSession(source: LabelSource): boolean {
  return source?.labels?.[WRAPPER_LABEL_KEY] === "opencode-native-ui";
}

/**
 * The mode an OpenCode session really runs in. One without the label started before
 * modes existed, or in an automation, and never asks.
 */
export function openCodeModeFromSession(source: LabelSource): string {
  return source?.labels?.[OPENCODE_NATIVE_MODE_LABEL_KEY] === "default" ? "default" : "skip";
}

export function openCodeModeLabel(mode: string): string {
  return OPENCODE_NATIVE_MODES.find((option) => option.value === mode)?.label ?? mode;
}
