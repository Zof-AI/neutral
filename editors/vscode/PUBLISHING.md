# Publishing the Neutral VS Code extension

The extension is not on the VS Code Marketplace or Open VSX yet, and this
repository has no publishing workflow for it. Until it does, a maintainer builds
a `.vsix` and attaches it to a GitHub release.

## Release a build

1. Open a pull request that bumps `version` in `editors/vscode/package.json` and
   adds a section to `editors/vscode/CHANGELOG.md`. Merge it.
2. Build the package from the merged commit, in `editors/vscode`:

   ```bash
   pnpm install --frozen-lockfile
   pnpm run build
   pnpm run package
   shasum -a 256 zof-neutral-vscode-<version>.vsix > zof-neutral-vscode-<version>.vsix.sha256
   ```

3. Install the `.vsix` into a clean VS Code and check it:

   ```bash
   code --install-extension zof-neutral-vscode-<version>.vsix
   ```

   Reload VS Code, start a local server (`zof-neutral server`) and run the
   **Zof Neutral: Open** command. An editor pane should show the running
   server's UI, not a blank page or an error.
4. Create a GitHub release tagged `vscode-v<version>` on the merged commit and
   attach the `.vsix` and `.sha256` files. The `vscode-v` prefix keeps these tags
   apart from the server's `v<version>` tags.

## Before the first marketplace release

- Register our own publisher on the VS Code Marketplace and the matching
  namespace on Open VSX, and set `publisher` in `package.json` to it. The current
  value is a placeholder we can't publish under.
- Keep the marketplace tokens out of this repository's plain secrets: put them in
  a protected GitHub environment that needs a maintainer's approval.
- Publish the same checked `.vsix` that is attached to the GitHub release.
