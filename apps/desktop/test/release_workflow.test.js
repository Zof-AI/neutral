// The signed release workflow, its preflight gate and the feed staging that
// keeps latest*.yml last.
const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const yaml = require("js-yaml");

const { run } = require("../scripts/release-preflight");
const { planFeed, stageFeed } = require("../scripts/stage-feed");
const { version: VERSION } = require("../package.json");

const ROOT = path.join(__dirname, "..");
const WORKFLOW_PATH = path.join(ROOT, "..", "..", ".github", "workflows", "desktop-release.yml");
const workflow = yaml.load(fs.readFileSync(WORKFLOW_PATH, "utf8"));
const TAG = `refs/tags/desktop-v${VERSION}`;

const quiet = { log() {} };

describe("release workflow", () => {
  const { build, publish, plan } = workflow.jobs;
  const win = workflow.jobs["build-windows"];
  const text = fs.readFileSync(WORKFLOW_PATH, "utf8");
  const stepIndex = (job, pred) => job.steps.findIndex(pred);
  const named = (name) => (s) => s.name === name;
  const isInstall = (s) => /pnpm install/.test(s.run ?? "");

  it("runs on desktop-v tags and by hand, never on pushes to branches", () => {
    assert.deepEqual(workflow.on.push, { tags: ["desktop-v*"] });
    assert.ok("workflow_dispatch" in workflow.on);
    assert.equal(workflow.permissions.contents, "read");
  });

  it("builds macOS, Windows and Linux through the release config", () => {
    const platforms = build.strategy.matrix.include.map((leg) => leg.platform).sort();
    assert.deepEqual(platforms, ["linux", "mac"]);
    assert.equal(win.env.PLATFORM, "win");
    for (const job of [build, win]) {
      const step = job.steps.find(named("Build installers"));
      assert.match(step.run, /--config build\/release\.config\.js --publish never/);
    }
  });

  it("requires signing whenever the run publishes", () => {
    for (const job of [build, win]) {
      assert.equal(job.env.PUBLISH, "${{ needs.plan.outputs.publish }}");
      const preflight = job.steps.find((s) => s.id === "preflight");
      assert.match(
        preflight.run,
        /if \[ "\$PUBLISH" = "true" \]; then flags\+=\(--require-signing\)/,
      );
      assert.match(
        preflight.run,
        /release-preflight\.js --platform "\$PLATFORM" .*"\$\{flags\[@\]\}"/,
      );
      assert.ok(job.steps.indexOf(preflight) < stepIndex(job, named("Build installers")));
    }
  });

  it("gives the preflight only whether each Apple secret is set, never its value", () => {
    const preflight = build.steps.find((s) => s.id === "preflight");
    for (const value of Object.values(preflight.env)) {
      assert.match(value, /secrets\.\w+ != '' && 'set' \|\| ''/);
    }
  });

  it("keeps secrets and the Azure login out of dependency installs", () => {
    for (const job of [build, win]) {
      const install = stepIndex(job, isInstall);
      const buildStep = stepIndex(job, named("Build installers"));
      job.steps.forEach((step, index) => {
        const usesSecrets = /secrets\./.test(JSON.stringify(step));
        if (usesSecrets) assert.ok(index > install, `${step.name} loads secrets after install`);
      });
      assert.doesNotMatch(JSON.stringify(job.env ?? {}), /secrets\.|vars\.AZURE/);
      assert.doesNotMatch(JSON.stringify(job), /GITHUB_ENV/);
      assert.ok(buildStep > install);
    }
    const login = stepIndex(win, (s) => String(s.uses).startsWith("azure/login"));
    assert.equal(
      login,
      stepIndex(win, named("Build installers")) - 1,
      "login comes just before the build",
    );
    assert.match(win.steps.find(isInstall).run, /--ignore-scripts/);
    assert.match(publish.steps.find(isInstall).run, /--ignore-scripts/);
  });

  it("grants an OIDC token only to Windows signing and publishing", () => {
    assert.equal(build.permissions["id-token"], undefined);
    assert.equal(plan.permissions, undefined);
    assert.equal(win.permissions["id-token"], "write");
    assert.equal(publish.permissions["id-token"], "write");
  });

  it("restores no dependency cache in release jobs", () => {
    assert.doesNotMatch(text, /cache:|actions\/cache/);
  });

  it("verifies the signatures it made before uploading the build", () => {
    for (const [job, check] of [
      [build, "Verify the macOS signature and notarisation"],
      [win, "Verify the Windows signature"],
    ]) {
      const upload = stepIndex(job, (s) => String(s.uses).startsWith("actions/upload-artifact"));
      const index = stepIndex(job, named(check));
      assert.ok(index !== -1 && index < upload, check);
      assert.match(job.steps[index].if, /steps\.preflight\.outputs\.signed == 'true'/);
    }
  });

  it("publishes only from a tag, after every build passed, and only signed macOS and Windows builds", () => {
    assert.deepEqual([...publish.needs].sort(), ["build", "build-windows", "plan"]);
    assert.equal(publish.if, "needs.plan.outputs.publish == 'true'");
    const downloads = publish.steps
      .filter((s) => String(s.uses).startsWith("actions/download-artifact"))
      .map((s) => s.with.name)
      .sort();
    assert.deepEqual(downloads, [
      "desktop-linux-unsigned",
      "desktop-mac-signed",
      "desktop-win-signed",
    ]);
    assert.equal(plan.environment, undefined, "the plan job sees no secrets");
  });

  it("uploads latest*.yml last, after the installers", () => {
    const uploads = publish.steps.filter((s) => /az storage blob upload-batch/.test(s.run ?? ""));
    assert.equal(uploads.length, 2);
    assert.match(uploads[0].run, /--source feed\/files/);
    assert.match(uploads[1].run, /--source feed\/manifests/);
    assert.equal(publish.steps.at(-1), uploads[1], "the manifests are the very last step");
    const stage = publish.steps.findIndex((s) => /stage-feed\.js/.test(s.run ?? ""));
    assert.ok(stage !== -1 && stage < publish.steps.indexOf(uploads[0]));
  });

  it("never overwrites a published version; only latest*.yml is replaced", () => {
    const [files, manifests] = publish.steps.filter((s) => /upload-batch/.test(s.run ?? ""));
    assert.match(files.run, /--overwrite false/);
    assert.doesNotMatch(files.run, /--overwrite true/);
    assert.match(files.run, /az storage blob exists[\s\S]*releases\/\$VERSION\/latest\.yml/);
    assert.match(files.run, /already on the feed[\s\S]*exit 1/);
    assert.ok(files.run.indexOf("blob exists") < files.run.indexOf("upload-batch"));
    assert.match(manifests.run, /--overwrite true/);
  });

  it("authenticates to Azure with OIDC, not a stored secret", () => {
    assert.doesNotMatch(text, /client-secret|AZURE_CLIENT_SECRET|creds:/);
    for (const step of publish.steps.filter((s) => /az storage/.test(s.run ?? ""))) {
      assert.match(step.run, /--auth-mode login/);
    }
  });

  it("names no storage account, container or signing account", () => {
    assert.match(text, /--account-name "\$UPDATE_FEED_STORAGE_ACCOUNT"/);
    assert.match(text, /--destination "\$UPDATE_FEED_CONTAINER"/);
    for (const name of ["ENDPOINT", "ACCOUNT", "CERTIFICATE_PROFILE", "PUBLISHER"]) {
      assert.match(
        text,
        new RegExp(
          `AZURE_TRUSTED_SIGNING_${name}: \\$\\{\\{ vars\\.AZURE_TRUSTED_SIGNING_${name} \\}\\}`,
        ),
      );
    }
  });
});

describe("release preflight", () => {
  it("plans a publish only for a desktop-v tag", () => {
    assert.equal(run(["--plan", "--ref", TAG], {}, quiet).outputs.publish, "true");
    assert.equal(run(["--plan", "--ref", "refs/heads/dev"], {}, quiet).outputs.publish, "false");
  });

  it("fails an unsigned release and says what is missing, without printing values", () => {
    const lines = [];
    const env = { CSC_LINK: "", APPLE_API_KEY_ID: "" };
    const result = run(["--platform", "mac", "--ref", TAG, "--require-signing"], env, {
      log: (l) => lines.push(l),
    });
    assert.equal(result.ok, false);
    assert.equal(result.outputs.signed, "false");
    assert.match(lines.join("\n"), /::error::A release must be signed.*CSC_LINK/);
  });

  it("warns, but builds, when a manual run is unsigned", () => {
    const lines = [];
    const result = run(
      ["--platform", "win", "--ref", "refs/heads/dev"],
      {},
      { log: (l) => lines.push(l) },
    );
    assert.equal(result.ok, true);
    assert.match(lines.join("\n"), /::warning::win build is unsigned/);
  });

  it("warns, but builds, when a manual run's signing is half set up", () => {
    const lines = [];
    const result = run(
      ["--platform", "win", "--ref", "refs/heads/dev"],
      { AZURE_CLIENT_ID: "i" },
      { log: (l) => lines.push(l) },
    );
    assert.equal(result.ok, true);
    assert.equal(result.outputs.signed, "false");
    assert.match(lines.join("\n"), /::warning::win build is unsigned.*CERTIFICATE_PROFILE/);
  });

  it("never echoes a secret value", () => {
    const lines = [];
    const secret = "do-not-print-this";
    run(
      ["--platform", "mac", "--ref", TAG, "--require-signing"],
      { CSC_LINK: secret },
      { log: (l) => lines.push(l) },
    );
    assert.doesNotMatch(lines.join("\n"), new RegExp(secret));
  });

  it("checks the feed settings", () => {
    assert.equal(run(["--feed"], {}, quiet).ok, false);
    const env = {
      UPDATE_FEED_STORAGE_ACCOUNT: "a",
      UPDATE_FEED_CONTAINER: "c",
      AZURE_CLIENT_ID: "i",
      AZURE_TENANT_ID: "t",
      AZURE_SUBSCRIPTION_ID: "s",
    };
    assert.equal(run(["--feed"], env, quiet).ok, true);
  });
});

function sha512(data) {
  return crypto.createHash("sha512").update(data).digest("base64");
}

function release(files, manifests) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "zof-feed-"));
  for (const [name, data] of Object.entries(files)) fs.writeFileSync(path.join(dir, name), data);
  for (const [name, entries] of Object.entries(manifests)) {
    const info = {
      version: VERSION,
      files: entries.map((url) => ({
        url,
        sha512: sha512(files[url] ?? ""),
        size: 1,
        blockMapSize: 9,
      })),
      path: entries[0],
      sha512: sha512(files[entries[0]] ?? ""),
      releaseDate: "2026-01-01T00:00:00.000Z",
    };
    fs.writeFileSync(path.join(dir, name), yaml.dump(info));
  }
  return dir;
}

const GOOD_FILES = {
  [`Zof-Neutral-Setup-${VERSION}.exe`]: "exe",
  [`Zof-Neutral-Setup-${VERSION}.exe.blockmap`]: "map",
  [`Zof-Neutral-${VERSION}-arm64-mac.zip`]: "zip",
  [`Zof-Neutral-${VERSION}-arm64.dmg`]: "dmg",
  [`Zof-Neutral-${VERSION}-arm64.dmg.blockmap`]: "dmg map",
  [`Zof-Neutral-${VERSION}-x86_64.AppImage`]: "appimage",
  [`Zof-Neutral-${VERSION}-amd64.deb`]: "deb",
};
const GOOD_MANIFESTS = {
  "latest.yml": [`Zof-Neutral-Setup-${VERSION}.exe`],
  "latest-mac.yml": [`Zof-Neutral-${VERSION}-arm64-mac.zip`, `Zof-Neutral-${VERSION}-arm64.dmg`],
  "latest-linux.yml": [`Zof-Neutral-${VERSION}-x86_64.AppImage`],
};

describe("feed staging", () => {
  it("puts installers in files/ and latest*.yml only in manifests/", () => {
    const dir = release(GOOD_FILES, GOOD_MANIFESTS);
    const out = fs.mkdtempSync(path.join(os.tmpdir(), "zof-feed-out-"));
    stageFeed(dir, out, VERSION);
    const files = fs.readdirSync(path.join(out, "files")).sort();
    const expected = Object.keys(GOOD_FILES).filter((name) => !name.endsWith(".dmg.blockmap"));
    assert.deepEqual(files, [...expected, "releases"].sort());
    assert.ok(
      !files.some((name) => name.endsWith(".yml")),
      "no manifest goes up with the installers",
    );
    assert.deepEqual(
      fs.readdirSync(path.join(out, "manifests")).sort(),
      Object.keys(GOOD_MANIFESTS).sort(),
    );
    // Kept per version so a rollback can re-upload them.
    assert.deepEqual(
      fs.readdirSync(path.join(out, "files", "releases", VERSION)).sort(),
      Object.keys(GOOD_MANIFESTS).sort(),
    );
  });

  it("refuses a release missing a platform's manifest", () => {
    const { "latest-mac.yml": _mac, ...rest } = GOOD_MANIFESTS;
    assert.throws(
      () => stageFeed(release(GOOD_FILES, rest), os.tmpdir(), VERSION),
      /latest-mac\.yml is missing/,
    );
  });

  it("refuses a manifest that names a file not in the release", () => {
    const manifests = { ...GOOD_MANIFESTS, "latest.yml": ["Zof-Neutral-Setup-9.9.9.exe"] };
    const { problems } = planFeed(release(GOOD_FILES, manifests), VERSION);
    assert.ok(problems.some((p) => /points at Zof-Neutral-Setup-9\.9\.9\.exe/.test(p)));
  });

  it("refuses a file whose bytes do not match the manifest", () => {
    const dir = release(GOOD_FILES, GOOD_MANIFESTS);
    fs.writeFileSync(path.join(dir, `Zof-Neutral-Setup-${VERSION}.exe`), "tampered");
    assert.match(planFeed(dir, VERSION).problems.join("\n"), /wrong sha512 for Zof-Neutral-Setup/);
  });

  it("refuses manifests for another version", () => {
    const dir = release(GOOD_FILES, GOOD_MANIFESTS);
    assert.match(planFeed(dir, "0.0.1").problems.join("\n"), /latest\.yml is for version/);
  });

  it("re-hashes the stapled DMG but still checks the zip that macOS updates download", () => {
    const dir = release(GOOD_FILES, GOOD_MANIFESTS);
    const dmg = `Zof-Neutral-${VERSION}-arm64.dmg`;
    fs.writeFileSync(path.join(dir, dmg), "dmg + staple ticket");
    const out = fs.mkdtempSync(path.join(os.tmpdir(), "zof-feed-out-"));
    stageFeed(dir, out, VERSION);
    const info = yaml.load(fs.readFileSync(path.join(out, "manifests", "latest-mac.yml"), "utf8"));
    const entry = info.files.find((f) => f.url === dmg);
    assert.equal(entry.sha512, sha512("dmg + staple ticket"));
    assert.equal(entry.size, "dmg + staple ticket".length);
    assert.equal(entry.blockMapSize, undefined, "the pre-staple blockmap size is dropped");
    assert.ok(!fs.readdirSync(path.join(out, "files")).some((n) => n.endsWith(".dmg.blockmap")));

    fs.writeFileSync(path.join(dir, `Zof-Neutral-${VERSION}-arm64-mac.zip`), "tampered");
    assert.match(planFeed(dir, VERSION).problems.join("\n"), /wrong sha512 for .*-mac\.zip/);
  });

  it("refreshes the top-level sha512 when it points at the stapled DMG", () => {
    const dmg = `Zof-Neutral-${VERSION}-arm64.dmg`;
    const manifests = {
      ...GOOD_MANIFESTS,
      "latest-mac.yml": [dmg, `Zof-Neutral-${VERSION}-arm64-mac.zip`],
    };
    const dir = release(GOOD_FILES, manifests);
    fs.writeFileSync(path.join(dir, dmg), "stapled");
    const out = fs.mkdtempSync(path.join(os.tmpdir(), "zof-feed-out-"));
    stageFeed(dir, out, VERSION);
    const info = yaml.load(fs.readFileSync(path.join(out, "manifests", "latest-mac.yml"), "utf8"));
    assert.equal(info.path, dmg);
    assert.equal(info.sha512, sha512("stapled"));
  });

  it("refuses a top-level sha512 that does not match its file", () => {
    const dir = release(GOOD_FILES, GOOD_MANIFESTS);
    const file = path.join(dir, "latest.yml");
    const info = yaml.load(fs.readFileSync(file, "utf8"));
    info.sha512 = sha512("other");
    fs.writeFileSync(file, yaml.dump(info));
    assert.match(planFeed(dir, VERSION).problems.join("\n"), /latest\.yml has a top-level sha512/);
  });
});
