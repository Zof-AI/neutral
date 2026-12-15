# Open workspace files in an editor

In the desktop app, the Files panel and file viewer have an outlined **Open**
button. Click it to open the current folder or file in the preferred editor, or
use its chevron to choose VS Code or Cursor. The selection is shared between
both controls.

Editor links are offered only when the desktop app can identify the session's
host as its own machine. Sessions on another host, browsers and mobile shells
hide the controls. The shell may ask permission to open the editor's protocol
link, and cannot check whether the editor is installed.

To verify, open a session hosted on this machine in the desktop app, choose
**Files**, and click **Open** beside the folder path. Open a file in the viewer
and repeat, and check the menu remembers the chosen editor.
