# Desktop builds and releases

The desktop version comes from [`package.json`](package.json). Signed releases
come from the `Desktop release` workflow
([`.github/workflows/desktop-release.yml`](../../.github/workflows/desktop-release.yml)),
which publishes to the update feed at `https://updates.zof.ai/desktop/`.
Unsigned builds are made by hand (below) or by a manual run of that workflow
on a branch, and are never published.

## Build locally

From the repository root, with Node.js 22.13 or newer and the repo's pnpm:

```bash
pnpm install --frozen-lockfile --filter ./apps/web --filter ./apps/desktop
cd apps/desktop
pnpm run build:overlay
# Release build (Neutral, ai.zof.neutral) into dist/, no signing, no publishing:
pnpm exec electron-builder --win --publish never -c.mac.identity=null   # or --mac / --linux
# Development build (Neutral Dev, ai.zof.neutral-dev) into dist-dev/:
pnpm run build:win   # or build:mac / build:linux
```

On macOS, add `--cpu x64 --cpu arm64` to the install: the build stops unless
the Keychain binding for both CPUs is present (`build/afterPack.js`). A Mac
build always makes both CPUs (Apple silicon and Intel), because `mac.target` in
`package.json` lists `x64` and `arm64`; passing `--arm64` on its own does not
limit it. Expect `Zof-Neutral-<version>-arm64.dmg` and
`Zof-Neutral-<version>-x64.dmg` (and the matching `-mac.zip` files) in `dist/`.

## Build in CI

Run **Actions → Desktop release → Run workflow** on a branch. It builds macOS,
Windows and Linux, signs only what is configured, and keeps the installers as
workflow artifacts for 14 days. It never publishes. (An older unsigned-only
workflow is kept as `ci/desktop-build-workflow.patch`; it is not installed.)

## Preview

Run **Actions → Desktop preview → Run workflow**. It builds a Windows installer
signed with Trusted Signing (the `desktop-release` environment; the run fails if
it is not validly signed) and unsigned macOS and Linux ones named
`…-<version>-preview.<n>-…-unsigned`, with `SHA256SUMS.txt`, as the
`desktop-preview` artifact (the checksums are also in the run summary). `<n>` is
the **preview_number** input, or the run number when blank. Tick **draft** to
also put them on a draft pre-release, which a person checks and publishes;
nothing reaches the update feed. What users see and do on each system:
[docs/desktop-preview.md](../../docs/desktop-preview.md) and `docs/download/`.

## Icons

The app icons use [Zip’s head and a small tab mark](icons/README.md). After updating the artwork, run
`node scripts/build-icons.js`; `node scripts/build-icons.js --check` (and
`test/build_icons.test.js`) fail when the icons are stale.

## Signed releases

The workflow builds macOS (dmg and zip, arm64 and x64), Windows (NSIS) and
Linux (AppImage, deb) with `--config build/release.config.js`, which adds
signing to `package.json`'s config only for a platform whose settings are all
present (`build/releaseConfig.js`). On a `desktop-v<version>` tag it then:

1. refuses to start if the tag does not match `package.json`'s version, or if
   macOS or Windows signing is not configured (a release is never unsigned);
2. verifies the signatures (`codesign`, `spctl`, `stapler`;
   `Get-AuthenticodeSignature`);
3. checks every `latest*.yml` names files in the release with the right sha512
   (`scripts/stage-feed.js`), uploads the installers and a copy of the
   manifests under `releases/<version>/`, and uploads `latest*.yml` **last**,
   so clients never see a manifest before its files.

A manual run on a branch builds and signs what it can and publishes nothing
(a platform whose signing is only partly set up is built unsigned, with a warning),
so Windows signing can be tested before the Apple account exists. Linux builds
are not signed; the sha512 in `latest-linux.yml` is their integrity check.

### Settings

All in the `desktop-release` GitHub environment. Protect it with required
reviewers, and limit deployments to `desktop-v*` tags plus the branches you
run manual builds from (e.g. `dev`); only tag runs publish. Names only; never
commit values.

| Name                                                          | Kind     | What                                                                       |
| ------------------------------------------------------------- | -------- | -------------------------------------------------------------------------- |
| `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | variable | Entra app used through OIDC by signing and publishing                      |
| `AZURE_TRUSTED_SIGNING_ENDPOINT`                              | variable | Trusted Signing account endpoint, e.g. `https://eus.codesigning.azure.net` |
| `AZURE_TRUSTED_SIGNING_ACCOUNT`                               | variable | Trusted Signing account name                                               |
| `AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE`                   | variable | Certificate profile name                                                   |
| `AZURE_TRUSTED_SIGNING_PUBLISHER`                             | variable | The certificate's subject CN, exactly; Windows updates check it            |
| `UPDATE_FEED_STORAGE_ACCOUNT`                                 | variable | Storage account holding the feed                                           |
| `UPDATE_FEED_CONTAINER`                                       | variable | Container served at `https://updates.zof.ai/desktop/`                      |
| `UPDATE_FEED_PATH`                                            | variable | Optional folder inside the container (e.g. `desktop` in `$web`)            |
| `MAC_CSC_LINK`                                                | secret   | Developer ID Application certificate, `.p12` as one-line base64            |
| `MAC_CSC_KEY_PASSWORD`                                        | secret   | Its password                                                               |
| `APPLE_API_KEY_P8`                                            | secret   | App Store Connect API key (`.p8` contents) for notarisation                |
| `APPLE_API_KEY_ID`, `APPLE_API_ISSUER`                        | secret   | That key's ID and issuer ID                                                |

Azure pieces: a federated credential on the Entra app for subject
`repo:Zof-AI/zof-neutral:environment:desktop-release`; the
_Trusted Signing Certificate Profile Signer_ role on the certificate profile;
_Storage Blob Data Contributor_ on the feed container; and HTTPS hosting for
`updates.zof.ai` in front of the container.

### Cut a release

1. Bump `version` in `package.json` and merge it.
2. Tag the merge commit `desktop-v<version>` and push the tag.
3. Approve the `desktop-release` environment when the run asks.

A version already on the feed is never replaced: the run stops if
`releases/<version>/` exists. If a publish fails after its upload started,
release the next version.

### Roll back

Re-upload the previous version's manifests over the live ones:

```bash
az storage blob download-batch --auth-mode login --account-name <account> \
  --source <container> --pattern '<path/>releases/<previous>/latest*.yml' --destination rollback
az storage blob upload-batch --auth-mode login --account-name <account> \
  --destination <container> --destination-path '<path>' \
  --source rollback/<path/>releases/<previous> --overwrite true \
  --content-cache-control 'no-cache, max-age=0'
```

New installs and not-yet-updated apps then get the previous version. Apps that
already updated stay on the bad version (electron-updater does not downgrade);
fix them by releasing a higher version.
