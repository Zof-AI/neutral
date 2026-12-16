// The packaged app's identity, update feed and installer metadata, read from
// package.json (electron-builder's config) and dev-app-update.yml.
const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const pkg = require("../package.json");

const FEED = "https://updates.zof.ai/desktop/";
const ROOT = path.join(__dirname, "..");
// The upstream name, built from fragments so the repo-wide rename leaves it alone.
const UPSTREAM_RE = new RegExp(["om", "ni", "gent"].join(""), "i");

describe("release config", () => {
  const build = pkg.build;

  it("names the app Zof Neutral with the ai.zof.neutral id", () => {
    assert.equal(build.appId, "ai.zof.neutral");
    assert.equal(build.productName, "Zof Neutral");
    assert.equal(pkg.productName, "Zof Neutral");
  });

  it("names every installer Zof-Neutral-*", () => {
    for (const [target, name] of [
      ["mac", build.mac.artifactName],
      ["dmg", build.dmg.artifactName],
      ["nsis", build.nsis?.artifactName],
      ["linux", build.linux.artifactName],
    ]) {
      assert.match(String(name), /^Zof-Neutral-/, target);
      assert.doesNotMatch(String(name), /\$\{productName\}/, target);
    }
  });

  it("dev builds name their installers Zof-Neutral-Dev-*", () => {
    for (const name of ["build", "build:mac", "build:linux", "build:win"]) {
      const script = pkg.scripts[name];
      for (const key of ["mac", "dmg", "nsis", "linux"]) {
        assert.match(script, new RegExp(`-c\\.${key}\\.artifactName="Zof-Neutral-Dev-`), name);
      }
      // Single quotes break the script under Windows' cmd.exe.
      assert.doesNotMatch(script, /'/, name);
    }
  });

  it("installs on Linux as zof-neutral, maintained by Zof AI support", () => {
    assert.equal(build.linux.executableName, "zof-neutral");
    assert.equal(build.linux.maintainer, "Zof AI <support@zofai.com>");
    assert.equal(pkg.author.email, "support@zofai.com");
  });

  it("checks for updates at the Zof feed on every platform", () => {
    const feeds = [build.publish, build.mac.publish, build.linux.publish, build.win.publish];
    for (const feed of feeds) {
      assert.deepEqual(feed, [{ provider: "generic", url: FEED }]);
    }
    const devFeed = fs.readFileSync(path.join(ROOT, "dev-app-update.yml"), "utf8");
    assert.match(devFeed, /^provider: generic$/m);
    assert.match(devFeed, new RegExp(`^url: ${FEED.replace(/[./]/g, "\\$&")}$`, "m"));
  });

  it("builds both Mac CPUs, as RELEASING.md says", () => {
    for (const target of build.mac.target) {
      assert.deepEqual([...target.arch].sort(), ["arm64", "x64"], target.target);
    }
    const releasing = fs.readFileSync(path.join(ROOT, "RELEASING.md"), "utf8");
    assert.match(releasing, /always makes both CPUs/);
  });

  it("is unsigned by default; only the release config signs", () => {
    assert.equal(build.mac.identity, null);
    assert.equal(build.mac.notarize, false);
    assert.equal(build.win.azureSignOptions, undefined);
  });

  it("ships no installer script and no upstream assets", () => {
    const resources = JSON.stringify(build.extraResources ?? []);
    assert.doesNotMatch(resources, /install_oss|platform-assets/);
  });

  it("never names the upstream project in the build config", () => {
    assert.doesNotMatch(JSON.stringify(pkg), UPSTREAM_RE);
  });
});

const { releaseConfig, releaseProblems, signingStatus } = require("../build/releaseConfig");

const MAC_ENV = {
  CSC_LINK: "cert",
  CSC_KEY_PASSWORD: "pw",
  APPLE_API_KEY: "/tmp/AuthKey.p8",
  APPLE_API_KEY_ID: "KEYID",
  APPLE_API_ISSUER: "issuer",
};
const WIN_ENV = {
  AZURE_TRUSTED_SIGNING_ENDPOINT: "https://example.codesigning.azure.net",
  AZURE_TRUSTED_SIGNING_ACCOUNT: "example-account",
  AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE: "example-profile",
  AZURE_TRUSTED_SIGNING_PUBLISHER: "Example Publisher",
  AZURE_CLIENT_ID: "client",
  AZURE_TENANT_ID: "tenant",
  AZURE_SUBSCRIPTION_ID: "subscription",
};
const VERSION = pkg.version;
const TAG = `refs/tags/desktop-v${VERSION}`;

describe("release signing config", () => {
  it("leaves the build unsigned when no signing variables are set", () => {
    const config = releaseConfig(pkg.build, {});
    assert.equal(config.mac.identity, null);
    assert.equal(config.mac.notarize, false);
    assert.equal(config.win.azureSignOptions, undefined);
    assert.deepEqual(config.publish, pkg.build.publish);
  });

  it("signs and notarises macOS with the CSC_LINK certificate when the Apple secrets are set", () => {
    const config = releaseConfig(pkg.build, MAC_ENV);
    assert.equal("identity" in config.mac, false);
    assert.equal(config.mac.notarize, true);
    assert.equal(config.dmg.sign, true);
    assert.equal(pkg.build.mac.identity, null, "package.json is not mutated");
  });

  it("signs Windows with Azure Trusted Signing when its variables are set", () => {
    const config = releaseConfig(pkg.build, WIN_ENV);
    assert.deepEqual(config.win.azureSignOptions, {
      endpoint: WIN_ENV.AZURE_TRUSTED_SIGNING_ENDPOINT,
      codeSigningAccountName: WIN_ENV.AZURE_TRUSTED_SIGNING_ACCOUNT,
      certificateProfileName: WIN_ENV.AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE,
      publisherName: WIN_ENV.AZURE_TRUSTED_SIGNING_PUBLISHER,
    });
    assert.deepEqual(config.win.target, pkg.build.win.target);
  });

  it("refuses half-configured signing instead of building unsigned", () => {
    assert.throws(
      () => releaseConfig(pkg.build, { CSC_LINK: "cert" }),
      /mac signing is half configured/,
    );
    const { AZURE_TRUSTED_SIGNING_PUBLISHER: _p, ...partialWin } = WIN_ENV;
    assert.throws(() => releaseConfig(pkg.build, partialWin), /AZURE_TRUSTED_SIGNING_PUBLISHER/);
  });

  it("builds unsigned with half-configured signing when the run publishes nothing", () => {
    const { AZURE_TRUSTED_SIGNING_PUBLISHER: _p, ...partialWin } = WIN_ENV;
    const env = { ...partialWin, CSC_LINK: "cert" };
    const config = releaseConfig(pkg.build, env, { allowPartial: true });
    assert.equal(config.win.azureSignOptions, undefined);
    assert.equal(config.mac.identity, null);
    assert.equal(config.mac.notarize, false);
    const problems = (requireSigning) =>
      releaseProblems({ platform: "win", env, requireSigning, ref: "", version: VERSION });
    assert.deepEqual(problems(false), []);
    assert.match(problems(true)[0], /win signing is half configured.*PUBLISHER/);
  });

  it("allows half-configured signing only when the workflow says it publishes nothing", () => {
    const file = path.join(ROOT, "build", "release.config.js");
    const load = (PUBLISH) => {
      const env = { PATH: process.env.PATH, CSC_LINK: "cert" };
      if (PUBLISH !== undefined) env.PUBLISH = PUBLISH;
      return spawnSync(process.execPath, [file], { env, encoding: "utf8" });
    };
    assert.equal(load("false").status, 0);
    for (const publish of ["true", "", undefined]) {
      assert.match(load(publish).stderr, /mac signing is half configured/, String(publish));
    }
  });

  it("treats blank values as missing", () => {
    assert.equal(signingStatus("mac", { ...MAC_ENV, CSC_LINK: "  " }).signed, false);
  });

  it("refuses an unsigned macOS or Windows release", () => {
    for (const platform of ["mac", "win"]) {
      const problems = releaseProblems({
        platform,
        env: {},
        requireSigning: true,
        ref: TAG,
        version: VERSION,
      });
      assert.equal(problems.length, 1, platform);
      assert.match(problems[0], /A release must be signed/);
    }
  });

  it("lets a signed release and an unsigned manual build through", () => {
    const env = { ...MAC_ENV, ...WIN_ENV };
    for (const platform of ["mac", "win", "linux"]) {
      assert.deepEqual(
        releaseProblems({ platform, env, requireSigning: true, ref: TAG, version: VERSION }),
        [],
      );
      assert.deepEqual(
        releaseProblems({
          platform,
          env: {},
          requireSigning: false,
          ref: "refs/heads/dev",
          version: VERSION,
        }),
        [],
      );
    }
  });

  it("refuses a tag that does not match the package version", () => {
    const problems = releaseProblems({ ref: "refs/tags/desktop-v0.0.1", version: VERSION });
    assert.match(problems[0], new RegExp(`tag desktop-v${VERSION.replace(/\./g, "\\.")}`));
  });
});
