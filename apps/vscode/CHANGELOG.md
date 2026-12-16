# Changelog

All notable changes to the Zof Neutral VS Code extension are documented here.

## [0.1.0]

Initial release — a minimal, iframe-only client for a locally running Zof Neutral
server.

- Open a running local Zof Neutral server in an editor-beside panel.
- **Zof Neutral: Open** command, available from the editor-title bar and the
command palette, plus an activity-bar view with an "Open Zof Neutral" button.
- Automatically discovers a local server via `~/.zof-neutral/local_server.pid`, or
point the extension at one with the `zof_neutral.serverUrl` setting. Localhost
servers only in this build.

