"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { desktopBrowserWindow, launchDesktop } = require("./desktopHarness");

const THIS_MACHINE_HOST_ID = "a".repeat(32);

// Launch with a live daemon enrolled for this machine; only `backend.sessionId`
// reports this host ID, every other session reports a remote host.
async function launchThisMachineDesktop({ backend, scratch, recordDir, preload = [] }) {
  const machineHome = path.join(scratch, "machine");
  const stateDir = path.join(machineHome, ".zof-neutral");
  fs.mkdirSync(path.join(stateDir, "daemons"), { recursive: true });
  fs.writeFileSync(
    path.join(stateDir, "config.yaml"),
    `host:\n  host_id: ${THIS_MACHINE_HOST_ID}\n`,
  );
  // Disk-backed enrollment and a live PID exercise the production predicate.
  fs.writeFileSync(
    path.join(stateDir, "daemons", "local.json"),
    JSON.stringify({
      pid: process.pid,
      target: backend.serverUrl,
      server_url: backend.serverUrl,
      mode: "server",
      host_id: THIS_MACHINE_HOST_ID,
    }),
  );
  const desktop = await launchDesktop({
    serverUrl: backend.serverUrl,
    recordDir,
    env: { HOME: machineHome, ZOF_NEUTRAL_CONFIG_HOME: stateDir },
    preload,
  });
  let sessionIsLocal = true;
  try {
    await desktop.window.route(/\/v1\/sessions\/[a-f0-9]+(?:\?.*)?$/, async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const response = await route.fetch();
      const body = await response.json();
      const local = body.id === backend.sessionId && sessionIsLocal;
      await route.fulfill({
        response,
        json: { ...body, host_id: local ? THIS_MACHINE_HOST_ID : "b".repeat(32) },
      });
    });
  } catch (error) {
    // The caller only cleans up a desktop this helper returns.
    await desktop.electronApp.close().catch(() => {});
    await desktop.stopDisplayCapture().catch(() => {});
    fs.rmSync(desktop.userDataDir, { recursive: true, force: true });
    throw error;
  }
  return {
    desktop,
    setSessionIsLocal: (value) => {
      sessionIsLocal = value;
    },
  };
}

async function sessionRailDiagnostics(window) {
  const state = {};
  let deadline;
  const nativeState = (async () => {
    const nativeWindow = await desktopBrowserWindow(window);
    try {
      state.native = await nativeWindow.evaluate((win) => ({
        windowId: win.id,
        webContentsId: win.webContents.id,
        visible: win.isVisible(),
        minimized: win.isMinimized(),
        focused: win.isFocused(),
        bounds: win.getBounds(),
      }));
    } finally {
      await nativeWindow.dispose();
    }
  })().catch((error) => {
    state.nativeError = error.message;
  });
  const rendererState = (async () => {
    state.renderer = await window.evaluate(() => {
      const toggle = document.querySelector('[data-component-id="chat.header.toggle_right_panel"]');
      const style = toggle && getComputedStyle(toggle);
      return {
        visibilityState: document.visibilityState,
        focused: document.hasFocus(),
        viewport: { width: innerWidth, height: innerHeight },
        toggle: toggle && {
          name: toggle.getAttribute("aria-label"),
          display: style.display,
          visibility: style.visibility,
          rect: toggle.getBoundingClientRect().toJSON(),
          isConnected: toggle.isConnected,
        },
      };
    });
    state.animationFrame = await window.evaluate(
      () =>
        new Promise((resolve) => {
          const frame = requestAnimationFrame(() => {
            clearTimeout(timer);
            resolve("fired");
          });
          const timer = setTimeout(() => {
            cancelAnimationFrame(frame);
            resolve("none within 1 s");
          }, 1000);
        }),
    );
  })().catch((error) => {
    state.rendererError = error.message;
    state.animationFrame = `probe failed: ${error.message}`;
  });
  try {
    await Promise.race([
      Promise.all([nativeState, rendererState]),
      new Promise((resolve) => {
        deadline = setTimeout(resolve, 1250);
      }),
    ]);
  } finally {
    clearTimeout(deadline);
  }
  state.animationFrame ??= "probe failed: diagnostic deadline exceeded";
  return state;
}

/** Open a session with its workspace rail expanded. */
async function openSessionRail(window, serverUrl, sessionId) {
  try {
    await window.goto(`${serverUrl}/c/${sessionId}`);
    await window.getByRole("button", { name: /^(Expand|Collapse) right panel$/ }).waitFor();
    const expand = window.getByRole("button", { name: "Expand right panel", exact: true });
    if (await expand.isVisible()) await expand.click();
  } catch (error) {
    const details = `\nSession rail state: ${JSON.stringify(await sessionRailDiagnostics(window))}`;
    const stack = error.stack;
    error.message += details;
    if (stack) error.stack = stack + details;
    throw error;
  }
}

/** The workspace shows tabs by default: "+" opens a New tab page that lists Browser. */
async function openNewBrowserTab(window) {
  await window.getByRole("button", { name: "New tab", exact: true }).click();
  await window.getByRole("option", { name: /^Browser/ }).click();
}

/** Open a session and add a Browser tab from the workspace strip's "New tab" page. */
async function openSessionBrowserTab(window, serverUrl, sessionId) {
  await openSessionRail(window, serverUrl, sessionId);
  try {
    await openNewBrowserTab(window);
  } catch (error) {
    // Name what the page offered instead, so a renamed control is obvious from the log.
    const offered = await window
      .evaluate(() => ({
        url: location.href,
        buttons: [...document.querySelectorAll("button,[role=menuitem]")]
          .map((el) => el.getAttribute("aria-label") || el.textContent.trim().slice(0, 40))
          .filter(Boolean),
      }))
      .catch((e) => String(e));
    error.message += `\nPage offered: ${JSON.stringify(offered)}`;
    throw error;
  }
}

module.exports = {
  THIS_MACHINE_HOST_ID,
  launchThisMachineDesktop,
  openNewBrowserTab,
  openSessionBrowserTab,
  openSessionRail,
};
