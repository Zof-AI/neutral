# Neutral desktop preview

This is a preview of the Neutral desktop app for Windows, macOS and Linux.

- **Windows** installer signed by Zof AI Inc. SmartScreen may still show a notice at first
  while the certificate gains reputation.
- **Linux** packages need no signing; check them against `SHA256SUMS.txt`.
- **macOS** is an unsigned preview until Apple signing is set up, so macOS warns you before
  the first launch.

Download, checksum and install steps for your system:
[Windows](https://github.com/Zof-AI/neutral/blob/main/docs/download/windows.md) ·
[macOS](https://github.com/Zof-AI/neutral/blob/main/docs/download/macos.md) ·
[Linux](https://github.com/Zof-AI/neutral/blob/main/docs/download/linux.md)

## Before you start

The desktop app connects to a running Neutral server. Either join a server someone already
runs (you need its address), or start your own with the
[Quick start](https://github.com/Zof-AI/neutral#quick-start) in the README.

To run agents on this computer, the app also needs the `zof-neutral` CLI. Install it with one
command:

- macOS and Linux: `curl -fsSL https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install_oss.sh | sh`
- Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install.ps1 | iex"`

If the app says "Neutral CLI not found", see the troubleshooting on your system's download
page.

## Choosing a local agent

On a first local visit, if the default terminal agent is unavailable, Neutral looks for
a ready agent on this computer that asks before running tools. It prefers agents with
visible credentials and respects your previous selection. A CLI may still ask you to sign
in or select a provider.

The composer shows each agent's permission mode. Agents marked **Runs without asking**
(for example Kimi Code, Hermes and the ACP entries) run tools without approval, so
Neutral never picks them for you; choose one only if that is what you want.

On Windows, choose **Cursor (ACP)**, **OpenCode (ACP)**, **Kiro (ACP)** or **Devin (ACP)**
to run the installed vendor CLI without tmux. These entries require a CLI version that
supports the Agent Client Protocol. For Cursor, sign in with `cursor-agent login` if
needed. For OpenCode, use `opencode auth login` if your chosen provider requires it.
The separate Cursor SDK option requires its own API key and the optional SDK.

## Updates

Starting with preview 6, Neutral checks for new desktop previews on GitHub at startup
and every six hours by default. You can also choose **Check for Updates**. When a
newer preview is available, **Open downloads page** takes you to that release.
Download the installer for your system, check its checksum and replace the app.
Your settings and saved servers stay. Previews never install automatically.

On preview 5 or earlier, [download the newer preview manually](https://github.com/Zof-AI/neutral/releases)
once to get these notifications.
