const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const {
  PRODUCT_NAME,
  APP_ID,
  RELEASES_URL,
  appDisplayName,
  appIdFor,
  userDataDir,
} = require("../src/branding");
const pkg = require("../package.json");

// The upstream name, built from fragments so the repo-wide rename leaves it alone.
const UPSTREAM_RE = new RegExp(["om", "ni", "gent"].join(""), "i");

describe("branding", () => {
  it("names the product Neutral", () => {
    assert.equal(PRODUCT_NAME, "Neutral");
    assert.equal(APP_ID, "ai.zof.neutral");
  });

  it("keeps package.json in step with the constants", () => {
    assert.equal(pkg.productName, PRODUCT_NAME);
    assert.equal(pkg.build.productName, PRODUCT_NAME);
    assert.equal(pkg.build.appId, APP_ID);
  });

  it("marks dev builds apart from release builds", () => {
    assert.equal(appDisplayName(false), "Neutral");
    assert.equal(appDisplayName(true), "Neutral Dev");
    assert.equal(appIdFor(false), "ai.zof.neutral");
    assert.equal(appIdFor(true), "ai.zof.neutral-dev");
  });

  it("dev package scripts use the dev app id and name", () => {
    for (const name of ["build", "build:mac", "build:linux", "build:win"]) {
      const script = pkg.scripts[name];
      assert.match(script, /-c\.appId=ai\.zof\.neutral-dev\b/, name);
      assert.match(script, /-c\.productName="Neutral Dev"/, name);
      assert.doesNotMatch(script, UPSTREAM_RE, name);
    }
  });

  it("keeps settings in the Zof Neutral folder after the rename, separate for dev", () => {
    const appData = path.join("C:", "Users", "u", "AppData", "Roaming");
    assert.equal(userDataDir(appData, false), path.join(appData, "Zof Neutral"));
    assert.equal(userDataDir(appData, true), path.join(appData, "Zof Neutral Dev"));
  });

  it("never shares a settings folder with an upstream install", () => {
    const appData = "/home/u/.config";
    for (const dev of [false, true]) {
      assert.doesNotMatch(userDataDir(appData, dev), UPSTREAM_RE);
    }
  });

  it("rejects a missing appData path", () => {
    assert.throws(() => userDataDir("", false), /appData/);
    assert.throws(() => userDataDir(undefined, true), /appData/);
  });
});

describe("download page", () => {
  it("points at the repository's current releases page", () => {
    assert.equal(RELEASES_URL, "https://github.com/Zof-AI/neutral/releases");
  });

  it("is the only releases link the app opens", () => {
    const main = fs.readFileSync(path.join(__dirname, "..", "src", "main.js"), "utf8");
    assert.doesNotMatch(main, /github\.com\/[^"'\s]+\/releases/);
    assert.match(main, /shell\.openExternal\(RELEASES_URL\)/);
  });
});
