#!/usr/bin/env node
// Collects the preview installers (Windows signed, the rest unsigned) and writes SHA256SUMS.txt:
//   node scripts/stage-preview.js <downloaded builds dir> <out dir> <version>
// Update manifests (latest*.yml) are left out: previews never reach the feed.

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

function previewFiles(version) {
  return [
    `Zof-Neutral-${version}-arm64-unsigned.dmg`,
    `Zof-Neutral-${version}-x64-unsigned.dmg`,
    `Zof-Neutral-Setup-${version}.exe`,
    `Zof-Neutral-${version}-x86_64-unsigned.AppImage`,
    `Zof-Neutral-${version}-amd64-unsigned.deb`,
  ];
}

function stagePreview(sourceDir, outDir, version) {
  const names = previewFiles(version);
  const missing = names.filter((name) => !fs.existsSync(path.join(sourceDir, name)));
  if (missing.length > 0) throw new Error(`Missing from the build: ${missing.join(", ")}.`);
  fs.mkdirSync(outDir, { recursive: true });
  const sums = names.map((name) => {
    const data = fs.readFileSync(path.join(sourceDir, name));
    fs.writeFileSync(path.join(outDir, name), data);
    return `${crypto.createHash("sha256").update(data).digest("hex")}  ${name}\n`;
  });
  fs.writeFileSync(path.join(outDir, "SHA256SUMS.txt"), sums.join(""));
  return names;
}

if (require.main === module) {
  const [sourceDir, outDir, version] = process.argv.slice(2);
  try {
    for (const name of stagePreview(sourceDir, outDir, version)) console.log(name);
  } catch (error) {
    console.log(`::error::${error.message}`);
    process.exit(1);
  }
}

module.exports = { previewFiles, stagePreview };
