// The unsigned preview: its build config, its hand-run workflow and the
// checksums, all kept apart from signed releases and the update feed.
const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { previewConfig, releaseConfig } = require("../build/releaseConfig");
const { previewFiles, stagePreview } = require("../scripts/stage-preview");
const pkg = require("../package.json");

const ROOT = path.join(__dirname, "..");
const WORKFLOWS = path.join(ROOT, "..", "..", ".github", "workflows");
// Windows checkouts turn LF into CRLF; the workflow assertions below are line-based.
const readText = (file) => fs.readFileSync(file, "utf8").replace(/\r\n/g, "\n");
const workflow = readText(path.join(WORKFLOWS, "desktop-preview.yml"));
const VERSION = "1.2.0-preview.3";

describe("unsigned preview config", () => {
  const config = previewConfig(pkg.build, "1.2.0", "3");

  it("seals the Mac app ad hoc and signs nothing with an identity", () => {
    assert.equal(config.mac.identity, "-");
    assert.equal(config.mac.hardenedRuntime, false);
    assert.equal(config.mac.notarize, false);
    assert.equal(config.win.azureSignOptions, undefined);
    assert.equal(pkg.build.mac.identity, null, "package.json is not mutated");
  });

  it("keeps the app's identity and update feed, so a signed release can replace it", () => {
    assert.equal(config.appId, pkg.build.appId);
    assert.equal(config.productName, pkg.build.productName);
    assert.deepEqual(config.publish, pkg.build.publish);
    assert.equal(config.detectUpdateChannel, false, "reads latest.yml, not preview.yml");
    assert.equal(config.extraMetadata.version, VERSION);
  });

  it("marks the app as a preview that macOS won't update in place", () => {
    assert.equal(config.extraMetadata.zofNeutralPreview, true);
    assert.equal(config.extraMetadata.zofNeutralMacSigned, undefined);
    const signed = releaseConfig(pkg.build, {
      CSC_LINK: "cert",
      CSC_KEY_PASSWORD: "pw",
      APPLE_API_KEY: "/tmp/AuthKey.p8",
      APPLE_API_KEY_ID: "KEYID",
      APPLE_API_ISSUER: "issuer",
    });
    assert.equal(signed.extraMetadata.zofNeutralMacSigned, true);
    assert.equal(releaseConfig(pkg.build, {}).extraMetadata, undefined);
  });

  it("says unsigned in every installer's name", () => {
    for (const section of [config.mac, config.dmg, config.nsis, config.linux]) {
      assert.match(section.artifactName, /-unsigned\.\$\{ext\}$/);
    }
    for (const name of previewFiles(VERSION)) assert.match(name, /-unsigned\.\w+$/);
  });

  it("needs a preview number", () => {
    for (const number of [undefined, "", "0", "1a", "-1"]) {
      assert.throws(() => previewConfig(pkg.build, "1.2.0", number), /PREVIEW_NUMBER/);
    }
    const file = path.join(ROOT, "build", "preview.config.js");
    const load = (env) => spawnSync(process.execPath, [file], { env, encoding: "utf8" });
    assert.equal(load({ PATH: process.env.PATH, PREVIEW_NUMBER: "1" }).status, 0);
    assert.notEqual(load({ PATH: process.env.PATH }).status, 0);
  });
});

describe("unsigned preview workflow", () => {
  it("names only folders and files that exist in this repository", () => {
    const repo = path.join(ROOT, "..", "..");
    const named = [
      ...workflow.matchAll(/working-directory: (\S+)/g),
      ...workflow.matchAll(/--filter \.\/(\S+)/g),
      ...workflow.matchAll(/require\("\.\/([^"]+)"\)/g),
      ...workflow.matchAll(/node (\S+\.js) /g),
    ].map((match) => match[1].replace(/\/dist$/, ""));
    assert.ok(named.length >= 4, named.join(", "));
    for (const name of named) assert.ok(fs.existsSync(path.join(repo, name)), name);
  });

  it("runs only by hand", () => {
    const triggers = workflow.slice(workflow.indexOf("\non:"), workflow.indexOf("\npermissions:"));
    assert.match(triggers.trim(), /^on:\n  workflow_dispatch:(\n    .*)*$/);
  });

  it("drafts a pre-release only when the person running it asks", () => {
    assert.match(workflow, /draft:\n\s+description: .*\n\s+type: boolean\n\s+default: false/);
    const draft = workflow.split("\n  draft:\n")[1];
    assert.match(draft, /\n    if: inputs\.draft == true\n/);
  });

  it("writes SHA256SUMS.txt without write access and keeps it with the installers", () => {
    const [before] = workflow.split("\n  draft:\n");
    const stage = before.split("\n  checksums:\n")[1];
    assert.ok(stage, "a checksums job");
    assert.match(stage, /stage-preview\.js builds preview/);
    assert.match(stage, /upload-artifact@[0-9a-f]{40}/);
    assert.match(stage, /name: desktop-preview\n/);
    assert.doesNotMatch(stage, /contents: write|pnpm|npm /);
  });

  it("publishes the notes the install page describes", () => {
    const notes = workflow.match(/--notes-file (\S+)/)[1];
    const text = readText(path.join(ROOT, "..", "..", notes));
    for (const words of ["Gatekeeper", "SmartScreen", "More info", "Run anyway", "Open Anyway", "SHA256SUMS.txt", "shasum -a 256", "Get-FileHash", "sha256sum"]) {
      assert.ok(text.includes(words), words);
    }
  });

  it("only drafts a pre-release that is never the latest; a person publishes it", () => {
    const create = workflow.slice(workflow.indexOf("gh release create"));
    for (const flag of ["--draft", "--prerelease", "--latest=false", "(unsigned preview)"]) {
      assert.ok(create.includes(flag), flag);
    }
    assert.doesNotMatch(workflow, /gh release edit|--draft=false/);
  });

  it("uses a tag that can't start a signed release", () => {
    assert.match(workflow, /gh release create "desktop-preview-v\$VERSION"/);
    const release = readText(path.join(WORKFLOWS, "desktop-release.yml"));
    assert.match(release, /tags: \["desktop-v\*"\]/);
  });

  it("reaches no signing secret, Azure login or update feed", () => {
    assert.doesNotMatch(workflow, /secrets\.|vars\.|azure|id-token|environment:|UPDATE_FEED/i);
    assert.doesNotMatch(workflow, /latest[^=\s]*\.yml/);
  });

  it("gives write access only to the job that runs no dependency code", () => {
    const [before, draft] = workflow.split("\n  draft:\n");
    assert.doesNotMatch(before, /contents: write/);
    assert.match(draft, /contents: write/);
    assert.doesNotMatch(draft, /pnpm|npm /);
  });
});

describe("unsigned preview files", () => {
  function builds(names) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "zof-preview-"));
    for (const name of names) fs.writeFileSync(path.join(dir, name), `bytes of ${name}`);
    return dir;
  }

  it("lists every installer in SHA256SUMS.txt and leaves manifests behind", () => {
    const names = previewFiles(VERSION);
    const out = path.join(builds([]), "out");
    stagePreview(builds([...names, "latest.yml"]), out, VERSION);
    assert.deepEqual(fs.readdirSync(out).sort(), [...names, "SHA256SUMS.txt"].sort());
    const expected = names.map(
      (name) =>
        `${crypto.createHash("sha256").update(`bytes of ${name}`).digest("hex")}  ${name}\n`,
    );
    assert.equal(fs.readFileSync(path.join(out, "SHA256SUMS.txt"), "utf8"), expected.join(""));
  });

  it("refuses a build with an installer missing", () => {
    const [first, ...rest] = previewFiles(VERSION);
    assert.throws(
      () => stagePreview(builds(rest), path.join(os.tmpdir(), "zof-preview-unused"), VERSION),
      new RegExp(first.replaceAll(".", "\\.")),
    );
  });
});
