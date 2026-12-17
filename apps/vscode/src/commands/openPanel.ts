/**
 * "Zof Neutral: Open" command.
 *
 * The Zof Neutral UI renders only in the editor-beside `WebviewPanel`, owned by the
 * shared `EditorPanelController`. `zof_neutral.open` simply ensures that panel is
 * open and revealed; the controller owns the singleton and the resolved local
 * server target.
 */
import * as vscode from "vscode";
import type { EditorPanelController } from "../panel/EditorPanelController";

export const OPEN_PANEL_COMMAND = "zof_neutral.open";

/** Register the `zof_neutral.open` command. Returns the disposable command. */
export function registerOpenPanel(
  context: vscode.ExtensionContext,
  controller: EditorPanelController,
): vscode.Disposable {
  const cmd = vscode.commands.registerCommand(OPEN_PANEL_COMMAND, () => {
    controller.ensure();
  });

  context.subscriptions.push(cmd);
  return cmd;
}
