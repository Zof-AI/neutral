# Neutral desktop for macOS

The macOS app is **not signed yet**, so macOS blocks the first launch. The steps below open
it anyway. Signed builds follow once Apple signing is set up.

## Download

- Apple silicon (M1 and later): [Zof-Neutral-0.25.0-preview.10-arm64-unsigned.dmg](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/Zof-Neutral-0.25.0-preview.10-arm64-unsigned.dmg)
- Intel: [Zof-Neutral-0.25.0-preview.10-x64-unsigned.dmg](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/Zof-Neutral-0.25.0-preview.10-x64-unsigned.dmg)
- [SHA256SUMS.txt](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/SHA256SUMS.txt)

## Check the download

In Terminal, in your downloads folder:

```sh
shasum -a 256 -c --ignore-missing SHA256SUMS.txt
```

It must print `OK` for your file. If it doesn't, delete the file and don't open it.

## Install and open

1. Open the `.dmg` and drag **Neutral** to **Applications**.
2. Open Neutral. macOS says Apple could not verify it. Click **Done** (not Move to Trash).
3. Open **System Settings → Privacy & Security**, scroll to **Security** and click
   **Open Anyway** next to the note about Neutral. Enter your password.
4. Open Neutral again and click **Open Anyway**. Later launches open straight away.

On macOS 14 or earlier: Control-click (right-click) Neutral in Applications, choose
**Open**, then **Open** again.

## Install the Neutral CLI

The app needs the `zof-neutral` CLI to run agents on this computer. In Terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install_oss.sh | sh
```

## Troubleshooting

- **"Neutral CLI not found"**: choose **Get started locally** to install it, or set the path
  on the install screen to `~/.local/bin/zof-neutral` (from source:
  `<your clone>/.venv/bin/zof-neutral`).
- **"Neutral is damaged"**: download the `.dmg` again and check it against
  `SHA256SUMS.txt`.
