// The preview: its build config, its hand-run workflow and the checksums, kept
// apart from the update feed. Only its Windows installer is signed.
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
const WIN_SIGNING = {
  AZURE_CLIENT_ID: "client",
  AZURE_TENANT_ID: "tenant",
  AZURE_SUBSCRIPTION_ID: "subscription",
  AZURE_TRUSTED_SIGNING_ENDPOINT: "https://example.codesigning.azure.net/",
  AZURE_TRUSTED_SIGNING_ACCOUNT: "account",
  AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE: "profile",
  AZURE_TRUSTED_SIGNING_PUBLISHER: "Example Publisher",
};
const job = (name) => {
  const start = workflow.indexOf(`\n  ${name}:\n`);
  assert.ok(start >= 0, `a ${name} job`);
  const rest = workflow.slice(start + 1);
  const end = rest.slice(1).search(/\n  [a-z-]+:\n/);
  return end < 0 ? rest : rest.slice(0, end + 1);
};

describe("preview config", () => {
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

  it("says unsigned in the name of every installer that is not signed", () => {
    for (const section of [config.mac, config.dmg, config.nsis, config.linux]) {
      assert.match(section.artifactName, /-unsigned\.\$\{ext\}$/);
    }
    for (const name of previewFiles(VERSION).filter((n) => !n.endsWith(".exe"))) {
      assert.match(name, /-unsigned\.\w+$/);
    }
  });

  it("signs the Windows installer with Trusted Signing and drops -unsigned from its name", () => {
    const signed = previewConfig(pkg.build, "1.2.0", "3", WIN_SIGNING);
    assert.deepEqual(signed.win.azureSignOptions, {
      endpoint: WIN_SIGNING.AZURE_TRUSTED_SIGNING_ENDPOINT,
      codeSigningAccountName: WIN_SIGNING.AZURE_TRUSTED_SIGNING_ACCOUNT,
      certificateProfileName: WIN_SIGNING.AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE,
      publisherName: WIN_SIGNING.AZURE_TRUSTED_SIGNING_PUBLISHER,
    });
    assert.doesNotMatch(signed.nsis.artifactName, /unsigned/);
    for (const section of [signed.mac, signed.dmg, signed.linux]) {
      assert.match(section.artifactName, /-unsigned\.\$\{ext\}$/);
    }
    assert.equal(signed.mac.identity, "-", "macOS stays ad hoc");
    assert.equal(previewFiles(VERSION).find((n) => n.endsWith(".exe")), `Zof-Neutral-Setup-${VERSION}.exe`);
  });

  it("refuses half-configured Windows signing", () => {
    const { AZURE_TRUSTED_SIGNING_PUBLISHER, ...partial } = WIN_SIGNING;
    assert.throws(() => previewConfig(pkg.build, "1.2.0", "3", partial), /PUBLISHER/);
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

describe("preview workflow", () => {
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

  it("publishes notes that link each system's download page", () => {
    const notes = workflow.match(/--notes-file (\S+)/)[1];
    const text = readText(path.join(ROOT, "..", "..", notes));
    assert.ok(text.includes("signed by Zof AI Inc."));
    for (const system of ["windows", "macos", "linux"]) {
      assert.ok(text.includes(`/docs/download/${system}.md`), system);
    }
  });

  it("gives each system's page its files, checksum command and first-launch steps", () => {
    const pages = {
      windows: ["SmartScreen", "More info", "Run anyway", "Get-FileHash", "install.ps1"],
      macos: ["not signed yet", "Open Anyway", "shasum -a 256", "install_oss.sh"],
      linux: ["sha256sum", "chmod +x", "apt install", "install_oss.sh"],
    };
    const linked = readText(path.join(ROOT, "..", "..", "docs", "download", "windows.md"));
    const version = linked.match(/desktop-preview-v(\d+\.\d+\.\d+-preview\.\d+)\//)[1];
    const files = previewFiles(version);
    const ownFile = { windows: /\.exe$/, macos: /\.dmg$/, linux: /\.(deb|AppImage)$/ };
    for (const [system, words] of Object.entries(pages)) {
      const text = readText(path.join(ROOT, "..", "..", "docs", "download", `${system}.md`));
      for (const word of [...words, "SHA256SUMS.txt", "Neutral CLI not found"]) {
        assert.ok(text.includes(word), `${system}: ${word}`);
      }
      for (const name of files.filter((n) => ownFile[system].test(n))) {
        assert.ok(text.includes(`desktop-preview-v${version}/${name}`), `${system}: ${name}`);
      }
    }
  });

  it("only drafts a pre-release that is never the latest; a person publishes it", () => {
    const create = workflow.slice(workflow.indexOf("gh release create"));
    for (const flag of ["--draft", "--prerelease", "--latest=false", "(preview)"]) {
      assert.ok(create.includes(flag), flag);
    }
    assert.doesNotMatch(workflow, /gh release edit|--draft=false/);
  });

  it("uses a tag that can't start a signed release", () => {
    assert.match(workflow, /gh release create "desktop-preview-v\$VERSION"/);
    const release = readText(path.join(WORKFLOWS, "desktop-release.yml"));
    assert.match(release, /tags: \["desktop-v\*"\]/);
  });

  it("lets only the Windows job reach signing, and nothing reaches the update feed", () => {
    const windows = job("build-windows");
    const others = workflow.replace(windows, "");
    assert.doesNotMatch(others, /secrets\.|vars\.|azure|id-token|environment:/i);
    assert.doesNotMatch(workflow, /secrets\.|UPDATE_FEED/);
    assert.doesNotMatch(workflow, /latest[^=\s]*\.yml/);
    assert.match(windows, /\n    environment: desktop-release\n/);
    assert.match(windows, /\n      id-token: write\n/);
    assert.match(windows, /azure\/login@[0-9a-f]{40}/);
    assert.match(windows, /az logout/);
  });

  it("refuses to ship an unsigned Windows installer", () => {
    const windows = job("build-windows");
    assert.match(windows, /release-preflight\.js --platform win .*--require-signing/);
    assert.match(windows, /--win --config build\/preview\.config\.js/);
    const verify = windows.slice(windows.indexOf("Verify the Windows signature"));
    assert.match(verify, /Get-AuthenticodeSignature/);
    assert.match(verify, /\$sig\.Status -ne 'Valid'/);
    assert.doesNotMatch(windows.slice(windows.indexOf("Verify the Windows signature")).split("\n      - ")[0], /if:/);
    assert.doesNotMatch(windows, /actions\/cache|cache:/);
  });

  it("takes the preview number from the person running it, or the run number", () => {
    assert.match(workflow, /preview_number:\n\s+description: .*\n\s+type: string\n\s+default: ""/);
    assert.match(workflow, /PREVIEW_NUMBER: \$\{\{ inputs\.preview_number \|\| github\.run_number \}\}/);
    assert.doesNotMatch(workflow, /GITHUB_RUN_NUMBER|run: .*inputs\./);
  });

  it("gives write access only to the job that runs no dependency code", () => {
    const [before, draft] = workflow.split("\n  draft:\n");
    assert.doesNotMatch(before, /contents: write/);
    assert.match(draft, /contents: write/);
    assert.doesNotMatch(draft, /pnpm|npm /);
  });
});

describe("preview files", () => {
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
