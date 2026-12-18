# Neutral desktop: unsigned preview

This is a preview of the Neutral desktop app for macOS, Windows and Linux. The installers
are **not signed** yet, so your system warns you before the first launch. Signed builds
follow once Apple and Microsoft have verified the company. Until then, check the download
against `SHA256SUMS.txt` before you open it.

## Before you start

The desktop app connects to a running Neutral server. Either join a server someone already
runs (you need its address), or start your own with the
[Quick start](https://github.com/Zof-AI/neutral#quick-start) in the README.

To run agents on this computer, the app also needs the `zof-neutral` CLI. Install it with one
command:

- macOS and Linux: `curl -fsSL https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install_oss.sh | sh`
- Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install.ps1 | iex"`

If the app says "Neutral CLI not found", it can run that install for you from **Get started
locally**, or you can set the path on the install screen (or, on the classic setup screen, with
the settings gear):

- Installed with the command above: `~/.local/bin/zof-neutral` (macOS, Linux) or
  `%USERPROFILE%\.local\bin\zof-neutral.exe` (Windows)
- Installed from source: `<your clone>/.venv/bin/zof-neutral` (macOS, Linux) or
  `<your clone>\.venv\Scripts\zof-neutral.exe` (Windows)

## Download

From [the preview release](https://github.com/Zof-AI/neutral/releases/tag/desktop-preview-v0.25.0-preview.7),
open **Assets** and take the file for your computer. Each name ends in
`-preview.<n>-…-unsigned`.

| System | File |
| --- | --- |
| macOS, Apple silicon (M1 and later) | `Zof-Neutral-<version>-arm64-unsigned.dmg` |
| macOS, Intel | `Zof-Neutral-<version>-x64-unsigned.dmg` |
| Windows 10 and 11 | `Zof-Neutral-Setup-<version>-unsigned.exe` |
| Linux, any distribution | `Zof-Neutral-<version>-x86_64-unsigned.AppImage` |
| Debian and Ubuntu | `Zof-Neutral-<version>-amd64-unsigned.deb` |

Download `SHA256SUMS.txt` too.

## Check the download

Run this in the folder you downloaded to. The result must match the line for your file in
`SHA256SUMS.txt`. If it doesn't, delete the file and don't open it.

- macOS (Terminal): `shasum -a 256 Zof-Neutral-*-unsigned.dmg`
- Windows (PowerShell): `Get-FileHash .\Zof-Neutral-Setup-*-unsigned.exe -Algorithm SHA256`
  (PowerShell prints the hash in capitals; the letters are the same.)
- Linux: `sha256sum --check --ignore-missing SHA256SUMS.txt` (prints `OK` for each file you have)

## macOS: Gatekeeper

1. Open the `.dmg` and drag **Neutral** to **Applications**.
2. Open Neutral. macOS refuses the first time:

   > "Neutral" Not Opened
   >
   > Apple could not verify "Neutral" is free of malware that may harm your Mac or
   > compromise your privacy.

   Click **Done** (not Move to Trash).
3. Open **System Settings → Privacy & Security** and scroll to **Security**. It says
   "Neutral" was blocked to protect your Mac. Click **Open Anyway** and enter your
   password.
4. Open Neutral again and click **Open Anyway** in the dialog. macOS remembers this
   choice; later launches open straight away.

On macOS 14 or earlier the message reads "Neutral" can't be opened because Apple cannot
check it for malicious software. Control-click Neutral in Applications, choose **Open**,
then **Open** again.

## Windows: SmartScreen

1. Your browser may say the file isn't commonly downloaded. In Edge, open the **…** menu
   on the download and choose **Keep**, then **Keep anyway**.
2. Run the installer. Windows shows:

   > Windows protected your PC
   >
   > Microsoft Defender SmartScreen prevented an unrecognized app from starting. Running
   > this app might put your PC at risk.

3. Click **More info**. It shows the file name and **Publisher: Unknown publisher**.
   Click **Run anyway**.

## Linux

Linux shows no warning. For the AppImage, make it executable and run it:
`chmod +x Zof-Neutral-*-unsigned.AppImage && ./Zof-Neutral-*-unsigned.AppImage`.
For the `.deb`: `sudo apt install ./Zof-Neutral-*-unsigned.deb`.

## Updates

Starting with preview 6, Neutral checks for new desktop previews on GitHub at startup
and every six hours by default. You can also choose **Check for Updates**. When a
newer preview is available, **Open downloads page** takes you to that release.
Download the installer for your system, check its checksum and replace the app.
Your settings and saved servers stay. Unsigned previews never install automatically.

On preview 5 or earlier, [download the newer preview manually](https://github.com/Zof-AI/neutral/releases)
once to get these notifications.
