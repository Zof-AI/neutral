const CODEX_NATIVE_WRAPPER = "codex-native-ui";
export const CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY =
  "zof_neutral.codex_native.collaboration_mode";

export type CodexPlanModeLabelSource =
  { labels?: Record<string, string | null> | null } | null | undefined;

export function isCodexNativeSession(source: CodexPlanModeLabelSource): boolean {
  return source?.labels?.["zof_neutral.wrapper"] === CODEX_NATIVE_WRAPPER;
}

export function codexPlanModeFromLabels(
  labels: Record<string, string | null> | null | undefined,
): boolean {
  return labels?.[CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY] === "plan";
}

export function codexPlanModeFromSession(source: CodexPlanModeLabelSource): boolean {
  if (!isCodexNativeSession(source)) return false;
  // What Codex's own terminal last reported, where the server keeps that apart from the choice.
  const reported = source?.labels?.["zof_neutral.codex_native.reported_collaboration_mode"];
  return reported ? reported === "plan" : codexPlanModeFromLabels(source?.labels);
}
