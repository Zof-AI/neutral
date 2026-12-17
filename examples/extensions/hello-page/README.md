# Hello Page extension

Reference implementation of a Zof Neutral V1 browser extension. It contributes a
primary-sidebar item and an isolated page, follows the host theme, navigates
through the parent, and stores a visit count in extension-scoped IndexedDB.

The generated `dist/extension.js` and `dist/extension.css` files are committed so
the Python package is installable without Node.js. Rebuild them after changing
`apps/web/src/`:

```bash
pnpm --filter @zof-neutral/extension-sdk build
pnpm --filter @zof-neutral/example-hello-extension build
```

Install the package into a Zof Neutral development environment and restart the
server so entry-point discovery runs again:

```bash
uv pip install -e examples/extensions/hello-page
uv run zof-neutral extensions doctor zof-neutral.hello-page
```

For a faster local UI loop, point the explicit development override at the
Python package root and restart the server after rebuilding:

```bash
export ZOF_NEUTRAL_EXTENSION_DEV_BUNDLES="{\"zof-neutral.hello-page\":\"$PWD/examples/extensions/hello-page/src/zof_neutral_hello_extension\"}"
```

This override trusts local files and logs a warning at server startup. Never set
it from user-controlled configuration.
