# Neutral desktop for Linux

Linux packages need no code signing and show no warning; check them against
`SHA256SUMS.txt`.

## Download

- Debian and Ubuntu: [Zof-Neutral-0.25.0-preview.10-amd64-unsigned.deb](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/Zof-Neutral-0.25.0-preview.10-amd64-unsigned.deb)
- Any distribution: [Zof-Neutral-0.25.0-preview.10-x86_64-unsigned.AppImage](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/Zof-Neutral-0.25.0-preview.10-x86_64-unsigned.AppImage)
- [SHA256SUMS.txt](https://github.com/Zof-AI/neutral/releases/download/desktop-preview-v0.25.0-preview.10/SHA256SUMS.txt)

## Check the download

In your downloads folder:

```sh
sha256sum --check --ignore-missing SHA256SUMS.txt
```

It must print `OK` for your file. If it doesn't, delete the file.

## Install

- `.deb`: `sudo apt install ./Zof-Neutral-0.25.0-preview.10-amd64-unsigned.deb`
- AppImage: `chmod +x Zof-Neutral-0.25.0-preview.10-x86_64-unsigned.AppImage && ./Zof-Neutral-0.25.0-preview.10-x86_64-unsigned.AppImage`

## Install the Neutral CLI

The app needs the `zof-neutral` CLI to run agents on this computer:

```sh
curl -fsSL https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install_oss.sh | sh
```

## Troubleshooting

- **"Neutral CLI not found"**: choose **Get started locally** to install it, or set the path
  on the install screen to `~/.local/bin/zof-neutral` (from source:
  `<your clone>/.venv/bin/zof-neutral`).
