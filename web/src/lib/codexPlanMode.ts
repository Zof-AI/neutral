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

const REPORTED_MODE_LABEL_KEY = "zof_neutral.codex_native.reported_collaboration_mode";

/** Whether Plan mode being on or off is only what Codex's terminal reported, not the choice. */
export function codexPlanReportedFromSession(source: CodexPlanModeLabelSource): boolean {
  const reported = source?.labels?.[REPORTED_MODE_LABEL_KEY];
  return !!reported && (reported === "plan") !== codexPlanModeFromLabels(source?.labels);
}

export function codexPlanModeFromSession(source: CodexPlanModeLabelSource): boolean {
  if (!isCodexNativeSession(source)) return false;
  // What Codex's own terminal last reported, where the server keeps that apart from the choice.
  const reported = source?.labels?.[REPORTED_MODE_LABEL_KEY];
  return reported ? reported === "plan" : codexPlanModeFromLabels(source?.labels);
}
