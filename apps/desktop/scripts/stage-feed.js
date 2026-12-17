#!/usr/bin/env node
// Splits release output into files/ (uploaded first) and manifests/ (uploaded
// last), after checking every manifest names files that exist with its sha512,
// so a client never reads a latest*.yml before the files it points at.
//   node scripts/stage-feed.js <artifact-dir> <out-dir> <version>

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const yaml = require("js-yaml");

const REQUIRED_MANIFESTS = ["latest.yml", "latest-mac.yml", "latest-linux.yml"];
const MANIFEST_RE = /^latest(-[a-z0-9-]+)?\.yml$/;
const INSTALLER_RE = /\.(dmg|zip|exe|AppImage|deb|blockmap)$/;
// The DMG is stapled after electron-builder hashed it, so its entry is
// refreshed and its stale blockmap dropped; macOS updates download the zip,
// which stays strictly checked.
const RESTAMPED_RE = /\.dmg$/;
const STALE_RE = /\.dmg\.blockmap$/;

function sha512(file) {
  return crypto.createHash("sha512").update(fs.readFileSync(file)).digest("base64");
}

function readManifest(dir, manifest) {
  return yaml.load(fs.readFileSync(path.join(dir, manifest), "utf8"));
}

function refreshStapled(info, dir) {
  for (const entry of info.files ?? []) {
    if (!RESTAMPED_RE.test(String(entry.url))) continue;
    const file = path.join(dir, entry.url);
    entry.sha512 = sha512(file);
    entry.size = fs.statSync(file).size;
    delete entry.blockMapSize;
  }
  // The top-level path/sha512 mirror one files entry (electron-updater 1.x/2.x).
  const top = (info.files ?? []).find((entry) => entry.url === info.path);
  if (top) info.sha512 = top.sha512;
  return info;
}

function planFeed(dir, version) {
  const names = fs.readdirSync(dir).filter((name) => fs.statSync(path.join(dir, name)).isFile());
  const manifests = names.filter((name) => MANIFEST_RE.test(name)).sort();
  const files = names.filter((name) => INSTALLER_RE.test(name) && !STALE_RE.test(name)).sort();
  const problems = [];

  for (const required of REQUIRED_MANIFESTS) {
    if (!manifests.includes(required)) problems.push(`${required} is missing.`);
  }
  for (const manifest of manifests) {
    const info = readManifest(dir, manifest);
    if (info?.version !== version) {
      problems.push(`${manifest} is for version ${info?.version}, not ${version}.`);
    }
    const entries = Array.isArray(info?.files) ? info.files : [];
    if (entries.length === 0) problems.push(`${manifest} lists no files.`);
    for (const entry of entries) {
      const name = String(entry.url ?? "");
      if (path.basename(name) !== name || !files.includes(name)) {
        problems.push(`${manifest} points at ${name}, which is not in this release.`);
      } else if (!RESTAMPED_RE.test(name) && sha512(path.join(dir, name)) !== entry.sha512) {
        problems.push(`${manifest} has the wrong sha512 for ${name}.`);
      }
    }
    if (info?.path !== undefined && !entries.some((entry) => entry.url === info.path)) {
      problems.push(`${manifest} has a top-level path ${info.path} that is not in its files.`);
    } else if (
      info?.path !== undefined &&
      !RESTAMPED_RE.test(info.path) &&
      entries.find((entry) => entry.url === info.path).sha512 !== info.sha512
    ) {
      problems.push(`${manifest} has a top-level sha512 that does not match ${info.path}.`);
    }
  }
  // Archived manifests make a rollback a copy of releases/<version>/ back to the root.
  const archive = manifests.map((name) => `releases/${version}/${name}`);
  return { files, archive, manifests, problems };
}

function stageFeed(dir, outDir, version) {
  const plan = planFeed(dir, version);
  if (plan.problems.length) {
    throw new Error(`The release is not ready to publish:\n- ${plan.problems.join("\n- ")}`);
  }
  const filesDir = path.join(outDir, "files");
  const manifestsDir = path.join(outDir, "manifests");
  fs.mkdirSync(path.join(filesDir, "releases", version), { recursive: true });
  fs.mkdirSync(manifestsDir, { recursive: true });
  for (const name of plan.files) fs.copyFileSync(path.join(dir, name), path.join(filesDir, name));
  for (const name of plan.manifests) {
    const text = yaml.dump(refreshStapled(readManifest(dir, name), dir), { lineWidth: -1 });
    fs.writeFileSync(path.join(filesDir, "releases", version, name), text);
    fs.writeFileSync(path.join(manifestsDir, name), text);
  }
  return plan;
}

if (require.main === module) {
  const [dir, outDir, version] = process.argv.slice(2);
  if (!dir || !outDir || !version) {
    console.error("usage: stage-feed.js <artifact-dir> <out-dir> <version>");
    process.exit(2);
  }
  try {
    const plan = stageFeed(dir, outDir, version);
    console.log(`Staged ${plan.files.length} files, then ${plan.manifests.join(", ")}.`);
  } catch (error) {
    console.log(`::error::${error.message.replace(/\n/g, "%0A")}`);
    process.exit(1);
  }
}

module.exports = { REQUIRED_MANIFESTS, planFeed, stageFeed };
