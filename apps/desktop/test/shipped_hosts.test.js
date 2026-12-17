// Every web host written into the shipped desktop code must be on this list,
// with the reason it is there. The owner's rule: the app contacts nothing on
// its own except the server the user connects to and Zof. A new hardcoded
// host fails this test until someone decides, here, why it is allowed.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const ROOT = path.join(__dirname, "..");
const pkg = require("../package.json");

// The upstream project's site, built from fragments so the repo-wide rename leaves it alone.
const UPSTREAM_SITE = ["om", "ni", "gent", ".ai"].join("");

/** host -> why it may appear in shipped code. */
const ALLOWED_HOSTS = {
  // Zof
  "updates.zof.ai": "Zof's desktop update feed (the only automatic request off the user's server).",
  "github.com":
    "User-clicked links to the Neutral repo, and the GitHub OAuth popup a connected server opens.",
  // OAuth popups a connected server's page opens after the user starts a sign-in (popupPolicy.js).
  "accounts.google.com": "OAuth popup, user-initiated.",
  "slack.com": "OAuth popup, user-initiated.",
  "mcp.atlassian.com": "OAuth popup, user-initiated.",
  "auth.atlassian.com": "OAuth popup, user-initiated.",
  "login.microsoftonline.com": "OAuth popup, user-initiated.",
  "login.salesforce.com": "OAuth popup, user-initiated.",
  "test.salesforce.com": "OAuth popup, user-initiated.",
  // uv's own installer and docs (cli_install.js); never run on its own.
  "astral.sh": "uv installer, run only from the user's own CLI setup.",
  "docs.astral.sh": "Text in an install error message.",
  // Setup page, only while the CLI is missing: a HEAD request, no user data.
  "pypi.org": "Checks zof-neutral is published before offering the in-app install.",
  // Not requests.
  "www.w3.org": "XML/SVG namespace, never fetched.",
};

/** Files packaged into the app (package.json build.files), as tracked sources. */
function shippedFiles() {
  const out = [];
  for (const pattern of pkg.build.files) {
    const dir = path.join(ROOT, pattern.replace(/\/\*\*\/\*$/, ""));
    // Build outputs from web/ (overlay, server-selector-v2) are checked in web/.
    if (!fs.existsSync(dir) || ["overlay", "server-selector-v2"].includes(path.basename(dir))) {
      continue;
    }
    const stack = [dir];
    while (stack.length > 0) {
      const d = stack.pop();
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) stack.push(p);
        else if (/\.(js|mjs|cjs|html|css|json)$/.test(e.name)) out.push(p);
      }
    }
  }
  return out;
}

/** Hosts in code (comment lines dropped). */
function hostsIn(text) {
  const hosts = new Set();
  for (const line of text.split("\n")) {
    if (/^\s*(\/\/|\*|\/\*|<!--)/.test(line)) continue;
    for (const m of line.matchAll(/\bhttps?:\/\/([a-z0-9.-]+\.[a-z]{2,})/gi)) {
      const host = m[1].toLowerCase();
      if (/(^|\.)(example|test|invalid|localhost)$/.test(host)) continue;
      hosts.add(host);
    }
  }
  return hosts;
}

describe("shipped hosts", () => {
  it("finds the shipped sources", () => {
    const files = shippedFiles().map((f) => path.relative(ROOT, f).replaceAll("\\", "/"));
    assert.ok(files.includes("src/main.js"));
    assert.ok(files.includes("setup/index.html"));
  });

  it("has no host outside the allow-list", () => {
    const unexpected = [];
    for (const file of shippedFiles()) {
      for (const host of hostsIn(fs.readFileSync(file, "utf8"))) {
        if (!Object.hasOwn(ALLOWED_HOSTS, host)) {
          unexpected.push(`${path.relative(ROOT, file)}: ${host}`);
        }
      }
    }
    assert.deepEqual(unexpected, []);
  });

  it("never names the upstream project's site in shipped code", () => {
    const hits = [];
    for (const file of shippedFiles()) {
      const rel = path.relative(ROOT, file).replaceAll("\\", "/");
      if (fs.readFileSync(file, "utf8").toLowerCase().includes(UPSTREAM_SITE)) hits.push(rel);
    }
    assert.deepEqual(hits, []);
  });

  it("checks for updates only on Zof's feed", () => {
    const feeds = [
      pkg.build.publish,
      pkg.build.mac.publish,
      pkg.build.linux.publish,
      pkg.build.win.publish,
    ].flatMap((list) => list.map((p) => p.url));
    for (const url of feeds) assert.equal(new URL(url).host, "updates.zof.ai");
    const devFeed = fs.readFileSync(path.join(ROOT, "dev-app-update.yml"), "utf8");
    assert.match(devFeed, /^url: https:\/\/updates\.zof\.ai\/desktop\/$/m);
  });

  it("the filter drops comments and test hosts", () => {
    const hosts = hostsIn(
      [
        "// see https://github.com/Zof-AI/zof-neutral#readme",
        " * https://evil.example",
        'fetch("https://a.test/x")',
        'const u = "https://updates.zof.ai/desktop/";',
      ].join("\n"),
    );
    assert.deepEqual([...hosts], ["updates.zof.ai"]);
  });
});
