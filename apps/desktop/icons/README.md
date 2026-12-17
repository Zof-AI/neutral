# App icons

Every file here is generated from the Zof mark in `apps/web/public/favicon.svg`
(its `class="mark"` polygons; the eyes belong to the mascot, not the icon) by
`scripts/build-icons.js`, a pure-Node script with no image tools or downloads:

```bash
cd apps/desktop
node scripts/build-icons.js          # rewrite the icons
node scripts/build-icons.js --check  # fail if any icon is stale
```

- `icon.icns` — macOS (`mac.icon`), PNG entries from 32 to 1024 px, drawn on
  Apple's icon grid (824 px plate in a 1024 px canvas).
- `icon.ico` — Windows installer and executable (`win.icon`), 16 to 256 px.
- `icon.png` — 1024 px, used at runtime for windows, dialogs and About.
- `icon.svg` — Linux launcher icon (`linux.icon`).
- `zof-mark.svg`, `zof-mark-dark.svg` — the bare mark for the setup page, for
  light and dark mode.

`test/build_icons.test.js` checks the file formats and that the checked-in
icons match the source mark.
