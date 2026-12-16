// electron-builder afterPack hook.
//
// macOS: refuses to produce an app without the native Keychain binding for
// its CPU: without it the Chrome cookie import can only fail. The app icon is
// icons/icon.icns (generated from the Zof mark by scripts/build-icons.js).
const fs = require("fs");
const path = require("path");

/** electron-builder's `Arch` values for the CPUs a macOS app is built for. */
const KEYCHAIN_BINDING_ARCHS = { 1: ["x64"], 3: ["arm64"], 4: ["x64", "arm64"] };

/**
 * The Keychain bindings the packed app lacks. A binding is one prebuilt
 * `keyring.darwin-<cpu>.node`, wherever the packager placed it.
 *
 * @param {string} resourcesDir the app bundle's `Contents/Resources`
 * @param {number} arch electron-builder's `Arch` value for this pack
 * @returns {string[]} missing file names, empty when the app is complete
 */
function missingKeychainBindings(resourcesDir, arch) {
  const wanted = (KEYCHAIN_BINDING_ARCHS[arch] ?? []).map((cpu) => `keyring.darwin-${cpu}.node`);
  const found = new Set();
  const pending = [resourcesDir];
  while (pending.length > 0) {
    const directory = pending.pop();
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      if (entry.isDirectory()) pending.push(path.join(directory, entry.name));
      else found.add(entry.name);
    }
  }
  return wanted.filter((name) => !found.has(name));
}

async function afterPack(context) {
  if (context.electronPlatformName !== "darwin") return;
  const appName = context.packager.appInfo.productFilename;
  const resourcesDir = path.join(context.appOutDir, `${appName}.app`, "Contents", "Resources");
  const missing = missingKeychainBindings(resourcesDir, context.arch);
  if (missing.length > 0) {
    throw new Error(
      `The packed app has no ${missing.join(" or ")}. Install both macOS bindings first: ` +
        "pnpm install --frozen-lockfile --filter ./apps/web --filter ./apps/desktop --cpu x64 --cpu arm64",
    );
  }
}

module.exports = afterPack;
module.exports.missingKeychainBindings = missingKeychainBindings;
