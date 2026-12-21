# Neutral desktop for Windows

The Windows installer is signed by Zof AI Inc. It runs on Windows 10 and 11.

## Download

- [Zof-Neutral-Setup-0.25.0-preview.10.exe](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/Zof-Neutral-Setup-0.25.0-preview.10.exe)
- [SHA256SUMS.txt](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/SHA256SUMS.txt)

## Check the download

In PowerShell, in your downloads folder:

```powershell
Get-FileHash .\Zof-Neutral-Setup-0.25.0-preview.10.exe -Algorithm SHA256
```

The hash must match the line for the file in `SHA256SUMS.txt` (PowerShell prints it in
capitals; the letters are the same). If it doesn't, delete the file.

## Install

Run the installer. While the certificate is new, Microsoft Defender SmartScreen may still
show "Windows protected your PC". Click **More info**, check that the publisher is
**Zof AI Inc.**, then click **Run anyway**. This notice goes away as the certificate
gains reputation.

## Install the Neutral CLI

The app needs the `zof-neutral` CLI to run agents on this computer. In PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install.ps1 | iex"
```

## Troubleshooting

- **"Neutral CLI not found"**: choose **Get started locally** to install it, or set the path
  on the install screen to `%USERPROFILE%\.local\bin\zof-neutral.exe` (from source:
  `<your clone>\.venv\Scripts\zof-neutral.exe`).
- **Agents on Windows**: choose an ACP agent (Cursor, OpenCode, Kiro or Devin) to run the
  vendor CLI without tmux. See [the preview notes](../desktop-preview.md).
