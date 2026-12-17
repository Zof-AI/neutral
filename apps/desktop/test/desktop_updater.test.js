// Direct unit tests for the desktop auto-updater module.
//
// Unlike update-main.test.js (which boots the whole main.js in a vm to prove
// the wiring is hooked up), this file requires the module normally and drives
// its API with in-memory fakes for every injected dependency. That keeps the
// updater's own behavior — config normalization, feed gating, consent, event
// broadcasts, manual-error surfacing, and the install handoff — tested at the
// unit boundary the refactor introduced.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const yaml = require("js-yaml");

const {
  createDesktopUpdater,
  describeUpdateError,
  normalizeUpdateConfig,
  isUpdateSecurityError,
  UPDATE_MODES,
  UPDATES_UNAVAILABLE_IN_DEV,
} = require("../src/desktop_updater");

// electron-updater's own HTTP error type, resolved the way electron-updater loads it.
const { createHttpError } = require(
  require.resolve("builder-util-runtime", {
    paths: [path.dirname(require.resolve("electron-updater/package.json"))],
  }),
);

const PINNED_ORIGIN = "https://server.example";
const CHALLENGE_PAGE =
  "<!DOCTYPE html><html><head><title>Security Checkpoint</title>" +
  '<script src="/challenge.js" integrity="sha512-c2lnbmF0dXJl"></script></head><body>' +
  "<noscript>Enable JavaScript to continue</noscript><script>solveChallenge()</script></body></html>";

/** The error electron-updater raises when the feed answers with an HTML error page. */
/** electron-updater's error when the feed has no latest*.yml (the generic provider's 404). */
function channelFileNotFound() {
  const cause = feedHttpError(404, "Not Found");
  return Object.assign(
    new Error(`Cannot find channel "latest.yml" update info: ${cause}`, { cause }),
    {
      code: "ERR_UPDATER_CHANNEL_FILE_NOT_FOUND",
    },
  );
}

function feedHttpError(statusCode, body = CHALLENGE_PAGE) {
  return createHttpError(
    { statusCode, statusMessage: "", headers: { "content-type": "text/html; charset=utf-8" } },
    `method: GET url: https://updates.example/latest-mac.yml?noCache=1\n\nData:\n${body}\n`,
  );
}

/**
 * Build a fully-faked updater plus handles for asserting on the injected deps.
 *
 * @param {object} [opts]
 * @param {Record<string, unknown>} [opts.settings] Initial persisted settings.
 * @param {boolean} [opts.isPackaged] Simulate a packaged build.
 * @param {boolean} [opts.forceDevUpdateConfig] Enable the development update config.
 * @param {boolean} [opts.updatesEnabled] Whether this build may use the update feed.
 * @param {boolean} [opts.pinnedSender] Whether IPC calls count as trusted.
 * @param {Array<{response: number}>} [opts.dialogResponses] Queued dialog answers.
 * @param {() => string} [opts.getCurrentVersion] Display-version override.
 */
function makeUpdater({
  settings = {},
  isPackaged = false,
  forceDevUpdateConfig = false,
  updatesEnabled = true,
  pinnedSender = true,
  dialogResponses = [{ response: 1 }],
  getCurrentVersion,
  fetchReleases,
  preview,
  canSelfInstall,
} = {}) {
  let store = { ...settings };
  const calls = {
    sent: [],
    showMessageBox: [],
    appQuit: 0,
    downloadUpdate: 0,
    downloadPage: 0,
    quitAndInstall: [],
    intervals: [],
    clearedIntervals: 0,
  };

  const win = {
    isDestroyed: () => false,
    webContents: {
      send: (channel, payload) => calls.sent.push({ channel, payload }),
    },
  };

  const autoUpdater = new EventEmitter();
  autoUpdater.autoDownload = true;
  autoUpdater.autoInstallOnAppQuit = true;
  autoUpdater.forceDevUpdateConfig = forceDevUpdateConfig;
  autoUpdater.checkForUpdates = () => {
    calls.checkForUpdates = (calls.checkForUpdates ?? 0) + 1;
    return Promise.resolve();
  };
  autoUpdater.downloadUpdate = () => {
    calls.downloadUpdate += 1;
    return Promise.resolve();
  };
  autoUpdater.quitAndInstall = (...args) => calls.quitAndInstall.push(args);

  const ipcHandlers = new Map();

  const deps = {
    app: {
      isPackaged,
      getVersion: () => "0.3.0",
      quit: () => {
        calls.appQuit += 1;
      },
    },
    BrowserWindow: {
      getAllWindows: () => [win],
      fromWebContents: () => win,
    },
    ipcMain: {
      handle: (channel, handler) => ipcHandlers.set(channel, handler),
    },
    dialog: {
      showMessageBox: (dialogWin, options) => {
        calls.showMessageBox.push({ win: dialogWin, options });
        return Promise.resolve(dialogResponses.shift() ?? { response: 1 });
      },
    },
    nativeImage: {
      createFromPath: () => ({ isEmpty: () => true }),
    },
    autoUpdater,
    loadSettings: () => ({ ...store }),
    saveSettings: (next) => {
      store = { ...next };
    },
    isPinnedOriginSender: () => pinnedSender,
    pinnedOrigin: () => PINNED_ORIGIN,
    iconPath: "/icons/icon.png",
    forceDevUpdateConfig,
    updatesEnabled,
    getCurrentVersion,
    fetchReleases,
    preview,
    canSelfInstall,
    openDownloadPage: async (tag) => {
      calls.tag = tag;
      calls.downloadPage += 1;
    },
  };

  const updater = createDesktopUpdater(deps);
  return {
    updater,
    autoUpdater,
    calls,
    ipcHandlers,
    win,
    event: { sender: {} },
    readSettings: () => ({ ...store }),
  };
}

function plain(value) {
  return JSON.parse(JSON.stringify(value));
}

describe("desktop_updater — pure helpers", () => {
  it("normalizes unknown/missing config to safe defaults", () => {
    assert.deepEqual(normalizeUpdateConfig({}), {
      mode: "default",
      autoInstall: true,
      skippedVersion: null,
    });
    assert.deepEqual(normalizeUpdateConfig({ update_mode: "bogus" }).mode, "default");
    assert.deepEqual(
      normalizeUpdateConfig({
        update_mode: "manual",
        update_auto_install: false,
        update_skipped_version: "0.4.0",
      }),
      { mode: "manual", autoInstall: false, skippedVersion: "0.4.0" },
    );
  });

  it("exposes the update-mode set and dev-unavailable message", () => {
    assert.deepEqual([...UPDATE_MODES].sort(), ["default", "manual", "none", "start"]);
    assert.match(UPDATES_UNAVAILABLE_IN_DEV, /unavailable in development/);
  });

  it("uses the production update endpoint in development", () => {
    const devConfig = yaml.load(
      fs.readFileSync(path.join(__dirname, "../dev-app-update.yml"), "utf8"),
    );
    const packageConfig = require("../package.json");

    assert.equal(devConfig.url, packageConfig.build.publish[0].url);
    assert.match(devConfig.url, /^https:\/\//);
  });

  it("checks for desktop updates only on Zof's feed, never upstream", () => {
    const packageConfig = require("../package.json");
    const devConfig = yaml.load(
      fs.readFileSync(path.join(__dirname, "../dev-app-update.yml"), "utf8"),
    );
    const feeds = [
      packageConfig.build.publish,
      packageConfig.build.mac?.publish,
      packageConfig.build.win?.publish,
      packageConfig.build.linux?.publish,
    ]
      .filter(Boolean)
      .flat()
      .map((entry) => entry.url);

    assert.ok(feeds.length >= 1);
    for (const url of [...feeds, devConfig.url]) {
      assert.equal(url, "https://updates.zof.ai/desktop/");
    }
  });

  it("classifies signing/integrity errors as security errors", () => {
    assert.equal(isUpdateSecurityError("sha512 mismatch"), true);
    assert.equal(isUpdateSecurityError("app is not signed"), true);
    assert.equal(isUpdateSecurityError("Cannot find latest.yml: 404"), false);
  });

  it("describes updater errors in one short line", () => {
    assert.equal(
      describeUpdateError(feedHttpError(429)),
      "The update server returned HTTP 429 (Too Many Requests). Try again later.",
    );
    assert.equal(
      describeUpdateError(feedHttpError(503)),
      "The update server returned HTTP 503 (Service Unavailable). Try again later.",
    );
    assert.equal(
      describeUpdateError(feedHttpError(403)),
      "The update server returned HTTP 403 (Forbidden).",
    );
    assert.equal(
      describeUpdateError(new Error("Cannot find latest.yml: 404\n    at Provider.request")),
      "Cannot find latest.yml: 404",
    );
    const longLine = describeUpdateError(new Error(`Cannot parse update info: ${"x".repeat(500)}`));
    assert.equal(longLine.length, 300);
    assert.ok(longLine.endsWith("…"));
  });
});

describe("desktop_updater — config persistence", () => {
  it("preserves unrelated settings keys when writing update config", () => {
    const h = makeUpdater({
      settings: {
        server_url: "https://server.example/app",
        window_bounds: { width: 1200, height: 800 },
        update_mode: "start",
      },
    });

    assert.deepEqual(
      plain(
        h.updater.setConfig({
          mode: "manual",
          autoInstall: false,
          skippedVersion: "0.4.0",
          ignored: "value",
        }),
      ),
      { mode: "manual", autoInstall: false, skippedVersion: "0.4.0" },
    );

    const saved = h.readSettings();
    assert.equal(saved.server_url, "https://server.example/app");
    assert.deepEqual(saved.window_bounds, { width: 1200, height: 800 });
    assert.equal(saved.update_mode, "manual");
    assert.equal(saved.update_auto_install, false);
    assert.equal(saved.update_skipped_version, "0.4.0");
    assert.equal(saved.mode, undefined);

    h.updater.setConfig({ mode: "bogus" });
    assert.equal(h.readSettings().update_mode, "manual");
  });
});

describe("desktop_updater — event wiring + broadcast", () => {
  it("broadcasts updater events and replays the latest status", () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();

    h.autoUpdater.emit("update-available", { version: "0.4.0" });

    assert.equal(h.autoUpdater.forceDevUpdateConfig, true);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "available",
      currentVersion: "0.3.0",
      info: { version: "0.4.0" },
    });
    assert.deepEqual(plain(h.calls.sent), [
      {
        channel: "zof-neutral:update-status",
        payload: {
          state: "available",
          currentVersion: "0.3.0",
          info: { version: "0.4.0" },
        },
      },
    ]);

    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "downloaded",
      currentVersion: "0.3.0",
      info: { version: "0.4.0" },
    });
  });

  it("uses an injected display version for update prompts", () => {
    const h = makeUpdater({
      forceDevUpdateConfig: true,
      settings: { update_mode: "manual" },
      getCurrentVersion: () => "0.2.0",
    });
    h.updater.init();

    h.autoUpdater.emit("update-available", { version: "0.4.0" });
    assert.equal(h.updater.getStatus().currentVersion, "0.2.0");

    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });
    assert.equal(h.updater.getStatus().currentVersion, "0.2.0");
  });

  it("start mode kicks off a check with no lingering periodic timer", () => {
    // "start" runs one check at launch (unlike "default", which also schedules
    // a 6-hour re-check); asserting on it avoids leaving a live interval that
    // would keep the test process alive.
    const h = makeUpdater({ isPackaged: true, settings: { update_mode: "start" } });
    h.updater.init();
    assert.equal(h.calls.checkForUpdates, 1);
  });
});

describe("desktop_updater — check errors", () => {
  it("restores the prior state after a background check fails", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "start" } });
    h.autoUpdater.checkForUpdates = () => {
      const err = new Error("background feed unavailable");
      h.autoUpdater.emit("checking-for-update");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    h.updater.init();
    await Promise.resolve();

    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle" });
  });

  it("keeps a background check quiet when nothing is published to the feed yet", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "start" } });
    const err = channelFileNotFound();
    h.autoUpdater.checkForUpdates = () => {
      h.autoUpdater.emit("checking-for-update");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    h.updater.init();
    await Promise.resolve();

    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle" });
  });

  for (const [label, makeError] of [
    ["the feed has no latest.yml", channelFileNotFound],
    ["the feed answers 404", () => feedHttpError(404, "Not Found")],
  ]) {
    it(`reports up to date on a manual check when ${label}`, async () => {
      const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
      h.updater.init();
      const err = makeError();
      h.autoUpdater.checkForUpdates = () => {
        h.autoUpdater.emit("checking-for-update");
        h.autoUpdater.emit("error", err);
        return Promise.reject(err);
      };

      await h.updater.checkForUpdates({ manual: true });
      assert.deepEqual(plain(h.updater.getStatus()), { state: "none" });
    });
  }

  it("keeps a background check quiet when the feed host does not resolve", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "start" } });
    h.autoUpdater.checkForUpdates = () => {
      const err = Object.assign(new Error("getaddrinfo ENOTFOUND updates.zof.ai"), {
        code: "ENOTFOUND",
      });
      h.autoUpdater.emit("checking-for-update");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    h.updater.init();
    await Promise.resolve();

    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle" });
  });

  it("surfaces manual check failures without a false available/none flip", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.checkForUpdates = () => {
      const err = new Error("Cannot find latest.yml: 404");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    await assert.rejects(h.updater.checkForUpdates({ manual: true }), /latest\.yml/);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "idle",
      lastError: "Cannot find latest.yml: 404",
    });
  });

  it("marks signing errors as error-security", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.checkForUpdates = () => {
      const err = new Error("sha512 checksum mismatch");
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };

    await assert.rejects(h.updater.checkForUpdates({ manual: true }), /sha512/);
    assert.equal(h.updater.getStatus().state, "error-security");
  });

  it("reports a blocked feed request by its HTTP status instead of the response page", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    const err = feedHttpError(429);
    h.autoUpdater.checkForUpdates = () => {
      h.autoUpdater.emit("error", err);
      return Promise.reject(err);
    };
    const expected = "The update server returned HTTP 429 (Too Many Requests). Try again later.";

    await assert.rejects(h.updater.checkForUpdates({ manual: true }), (rejection) => {
      assert.equal(rejection.message, expected);
      assert.equal(rejection.cause, err);
      return true;
    });
    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle", lastError: expected });

    h.autoUpdater.emit("checking-for-update");
    h.autoUpdater.checkForUpdates = () => Promise.reject(err);
    await assert.rejects(h.updater.checkForUpdates({ manual: true }), { message: expected });
    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle", lastError: expected });
  });
});

describe("desktop_updater — downloads", () => {
  it("preserves a downloaded update instead of re-checking", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });

    await h.updater.checkForUpdates({ manual: true });
    h.autoUpdater.emit("checking-for-update");
    h.autoUpdater.emit("update-not-available");

    assert.equal(h.calls.checkForUpdates ?? 0, 0);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "downloaded",
      currentVersion: "0.3.0",
      info: { version: "0.4.0" },
    });
  });

  it("broadcasts a cached 0% state as soon as downloading starts", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    let finishDownload;
    h.autoUpdater.downloadUpdate = () =>
      new Promise((resolve) => {
        finishDownload = resolve;
      });

    const download = h.updater.downloadUpdate();
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "downloading",
      progress: { percent: 0 },
    });

    finishDownload();
    await download;
  });

  it("leaves downloading state and exposes a retryable error", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.emit("download-progress", { percent: 42 });
    h.autoUpdater.downloadUpdate = () => Promise.reject(new Error("download interrupted"));

    await assert.rejects(h.updater.downloadUpdate(), /download interrupted/);
    assert.deepEqual(plain(h.updater.getStatus()), {
      state: "idle",
      lastError: "download interrupted",
    });

    const err = feedHttpError(503);
    h.autoUpdater.downloadUpdate = () => Promise.reject(err);
    const expected = "The update server returned HTTP 503 (Service Unavailable). Try again later.";
    await assert.rejects(h.updater.downloadUpdate(), (rejection) => {
      assert.equal(rejection.message, expected);
      assert.equal(rejection.cause, err);
      return true;
    });
    assert.deepEqual(plain(h.updater.getStatus()), { state: "idle", lastError: expected });
  });
});

describe("desktop_updater — development update config gating", () => {
  it("does not offer production updates to a packaged dev build", async () => {
    const h = makeUpdater({ isPackaged: true, updatesEnabled: false });
    h.updater.init();
    assert.equal(h.calls.checkForUpdates ?? 0, 0);
    await assert.rejects(h.updater.checkForUpdates({ manual: true }), /unavailable in development/);
  });

  it("blocks manual paths when the feed is unavailable in development", async () => {
    const h = makeUpdater({ settings: { update_mode: "manual" } });
    h.updater.registerIpc();

    await Promise.all(
      [
        "zof-neutral:update-check",
        "zof-neutral:update-download",
        "zof-neutral:update-install",
        "zof-neutral:set-update-config",
      ].map((channel) =>
        assert.rejects(
          h.ipcHandlers.get(channel)(h.event, { mode: "manual" }),
          /unavailable in development/,
        ),
      ),
    );
    assert.equal(h.calls.showMessageBox.length, 0);
    assert.equal(h.calls.checkForUpdates ?? 0, 0);
    assert.equal(h.calls.downloadUpdate, 0);
    assert.equal(h.updater.installPending, false);
  });
});

describe("desktop_updater — IPC trust + consent", () => {
  it("rejects every privileged handler from a non-pinned sender", async () => {
    const h = makeUpdater({ pinnedSender: false });
    h.updater.registerIpc();

    const cases = [
      ["zof-neutral:get-update-config", []],
      ["zof-neutral:get-update-status", []],
      ["zof-neutral:update-check", []],
      ["zof-neutral:update-download", []],
      ["zof-neutral:update-install", []],
      ["zof-neutral:set-update-config", [{ mode: "manual" }]],
    ];
    await Promise.all(
      cases.map(([channel, args]) =>
        assert.rejects(
          Promise.resolve().then(() => h.ipcHandlers.get(channel)(h.event, ...args)),
          /connected server page/,
        ),
      ),
    );
  });

  it("prompts and runs each privileged action when approved", async () => {
    // download
    let h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.updater.registerIpc();
    await h.ipcHandlers.get("zof-neutral:update-download")(h.event);
    assert.equal(h.calls.showMessageBox.length, 1);
    assert.equal(h.calls.showMessageBox[0].options.message, "Download a Neutral update?");
    assert.equal(h.calls.downloadUpdate, 1);

    // set-config
    h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "start" } });
    h.updater.init();
    h.updater.registerIpc();
    await h.ipcHandlers.get("zof-neutral:set-update-config")(h.event, { mode: "manual" });
    assert.equal(h.calls.showMessageBox[0].options.message, "Change Neutral update settings?");
    assert.equal(h.readSettings().update_mode, "manual");
  });

  it("does not let a denied consent run the action", async () => {
    const h = makeUpdater({
      forceDevUpdateConfig: true,
      settings: { update_mode: "start" },
      dialogResponses: [{ response: 0 }],
    });
    h.updater.init();
    h.updater.registerIpc();

    await assert.rejects(h.ipcHandlers.get("zof-neutral:update-download")(h.event), /approved/);
    assert.equal(h.calls.downloadUpdate, 0);
  });
});

describe("desktop_updater — install handoff", () => {
  it("routes an approved install through before-quit to quitAndInstall", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.autoUpdater.emit("update-downloaded", { version: "0.4.0" });
    h.updater.registerIpc();

    await h.ipcHandlers.get("zof-neutral:update-install")(h.event);
    assert.equal(h.calls.showMessageBox.length, 1);
    assert.equal(h.updater.installPending, true);
    assert.equal(h.calls.appQuit, 1);

    assert.equal(h.updater.quitAndInstallIfPending(), true);
    assert.deepEqual(h.calls.quitAndInstall, [[false, true]]);
  });

  it("install fails cleanly when no update is downloaded", async () => {
    const h = makeUpdater({ forceDevUpdateConfig: true, settings: { update_mode: "manual" } });
    h.updater.init();
    h.updater.registerIpc();

    await assert.rejects(
      h.ipcHandlers.get("zof-neutral:update-install")(h.event),
      /No downloaded update/,
    );
    assert.equal(h.updater.installPending, false);
    assert.equal(h.calls.appQuit, 0);
    // Nothing pending → the before-quit handoff is a no-op.
    assert.equal(h.updater.quitAndInstallIfPending(), false);
    assert.deepEqual(h.calls.quitAndInstall, []);
  });
});

describe("desktop_updater — a copy the OS won't update in place", () => {
  it("opens the download page instead of downloading, without an error", async () => {
    const h = makeUpdater({ isPackaged: true, preview: true, canSelfInstall: false });
    h.updater.init();
    h.autoUpdater.emit("update-available", { version: "0.4.0" });
    assert.equal(h.updater.getStatus().state, "available");
    assert.equal(h.updater.getStatus().manualDownload, true);

    await h.updater.downloadUpdate();
    assert.equal(h.calls.downloadPage, 1);
    assert.equal(h.calls.downloadUpdate, 0);
    assert.equal(h.updater.getStatus().state, "available");
    assert.equal(h.updater.getStatus().lastError, undefined);
  });

  it("does the same for a server page's update button, with nothing to approve", async () => {
    const h = makeUpdater({ isPackaged: true, canSelfInstall: false });
    h.updater.registerIpc();
    await h.ipcHandlers.get("zof-neutral:update-download")(h.event);
    assert.equal(h.calls.downloadPage, 1);
    assert.equal(h.calls.downloadUpdate, 0);
    assert.deepEqual(h.calls.showMessageBox, []);
  });

  it("lets a Windows or Linux preview update itself to a signed release", async () => {
    const h = makeUpdater({ isPackaged: true, preview: true });
    h.updater.init();
    assert.equal(h.updater.getStatus().preview, true);
    assert.equal(h.updater.getStatus().manualDownload, undefined);
    await h.updater.downloadUpdate();
    assert.equal(h.calls.downloadUpdate, 1);
    assert.equal(h.calls.downloadPage, 0);
  });
});

describe("desktop preview notifications", () => {
  const preview = {
    isPackaged: true,
    preview: true,
    settings: { update_mode: "manual" },
    getCurrentVersion: () => "0.24.0-preview.5",
  };
  const release = {
    draft: false,
    prerelease: true,
    assets: [{ name: "SHA256SUMS.txt" }],
    tag_name: "desktop-preview-v0.24.0-preview.10",
    html_url: "https://untrusted.example",
  };

  it("offers only the newest published preview and opens its tag after a stable 404", async () => {
    const h = makeUpdater({
      ...preview,
      fetchReleases: async (url) => {
        assert.equal(new URL(url).hostname, "api.github.com");
        return {
          ok: true,
          json: async () => [
            release,
            { ...release, tag_name: "desktop-preview-v0.24.0-preview.9" },
            { ...release, tag_name: "desktop-preview-v0.25.0-preview.1", draft: true },
            { ...release, tag_name: "desktop-preview-v0.26.0-preview.1", assets: [] },
            { ...release, tag_name: "desktop-preview-v0.27.0-preview.1/other" },
            { ...release, tag_name: "v1.0.0" },
          ],
        };
      },
    });
    h.updater.init();
    h.updater.registerIpc();
    h.autoUpdater.checkForUpdates = async () => {
      const error = channelFileNotFound();
      h.autoUpdater.emit("error", error);
      throw error;
    };
    await h.updater.checkForUpdates({ manual: true });
    assert.deepEqual(h.updater.getStatus(), {
      state: "available",
      preview: true,
      manualDownload: true,
      currentVersion: "0.24.0-preview.5",
      info: { version: "0.24.0-preview.10" },
    });
    assert.equal(h.calls.downloadPage, 0);
    await h.ipcHandlers.get("zof-neutral:update-download")(h.event);
    assert.equal(h.calls.tag, release.tag_name);
    assert.equal(h.calls.downloadUpdate, 0);
  });

  it("checks on startup by default and respects disabled background checks", async () => {
    for (const mode of ["none", "manual", "default"]) {
      let requests = 0;
      const h = makeUpdater({
        ...preview,
        settings: { update_mode: mode },
        fetchReleases: async () => {
          requests++;
          return { ok: true, json: async () => [release] };
        },
      });
      h.updater.init();
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(requests, mode === "default" ? 1 : 0);
      assert.equal(h.updater.getStatus().state, mode === "default" ? "available" : "idle");
    }
  });

  it("keeps signed releases on the normal update path", async () => {
    const h = makeUpdater({ ...preview, fetchReleases: () => assert.fail("unexpected lookup") });
    h.updater.init();
    h.autoUpdater.checkForUpdates = async () => {
      h.autoUpdater.emit("update-available", { version: "0.24.0" });
      return { isUpdateAvailable: true };
    };
    await h.updater.checkForUpdates();
    assert.equal(h.updater.getStatus().info.version, "0.24.0");
    await h.updater.downloadUpdate();
    assert.equal(h.calls.downloadUpdate, 1);
  });

  it("ignores current and older versions even without an active native updater", async () => {
    const h = makeUpdater({
      ...preview,
      fetchReleases: async () => ({
        ok: true,
        json: async () =>
          [5, 4].map((n) => ({
            ...release,
            tag_name: `desktop-preview-v0.24.0-preview.${n}`,
          })),
      }),
    });
    h.updater.init();
    h.autoUpdater.checkForUpdates = async () => null;
    await h.updater.checkForUpdates({ manual: true });
    assert.equal(h.updater.getStatus().state, "none");
  });

  it("coalesces checks and only reports a GitHub outage for a manual check", async () => {
    let requests = 0;
    const h = makeUpdater({
      ...preview,
      fetchReleases: async () => {
        requests++;
        return { ok: false, status: 403 };
      },
    });
    h.updater.init();
    assert.equal(requests, 0);
    await assert.rejects(h.updater.checkForUpdates(), /HTTP 403/);
    assert.equal(h.updater.getStatus().lastError, undefined);
    const pending = h.updater.checkForUpdates();
    assert.equal(h.updater.checkForUpdates({ manual: true }), pending);
    await assert.rejects(pending, /HTTP 403/);
    assert.match(h.updater.getStatus().lastError, /HTTP 403/);
    assert.equal(requests, 2);
  });
});
