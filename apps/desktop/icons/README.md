# Zip app icons

The desktop and touch icons use Zip’s original head in
`apps/web/src/components/zip/art/head.webp`. The template in
`apps/desktop/scripts/zip-icon.svg` adds the eyes and background. The smaller
`apps/web/public/favicon.svg` has broader highlights and a light outline for
browser tabs. The generator uses local WebAssembly modules from the desktop
development dependencies.

From the repository root, after installing dependencies with pnpm, run

```bash
node apps/desktop/scripts/build-icons.js
node apps/desktop/scripts/build-icons.js --check
node --test apps/desktop/test/build_icons.test.js
```

- `icon.icns` contains macOS sizes from 32 to 1024 px with Apple's grid margin.
- `icon.ico` contains Windows installer and executable sizes from 16 to 256 px.
- `icon.png` is the 1024 px Linux launcher and desktop runtime icon.
- `apple-touch-icon.png` is the 180 px home screen icon.
- `zip-tab.png` is generated for both web public assets and Azure branding.

The separate `zof-mark.svg` and `zof-mark-dark.svg` setup logos are maintained independently.
