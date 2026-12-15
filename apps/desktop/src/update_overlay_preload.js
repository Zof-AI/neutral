// Preload for the desktop update overlay (electron/overlay/update-overlay.html).
//
// The overlay is a bundled, TRUSTED shell surface — unlike the remote server
// page — so it drives the updater over its own `zof-neutral:overlay-*` channels
// (main verifies the sender frame), bypassing the server-page IPC that requires
// a pinned origin + per-action consent dialog. Clicking the shell's own toast
// IS the user's consent.
//
// It exposes `window.zofNeutralDesktop` in the exact shape the web
// `updateBridge()` reads (kind + `updates`), so the reused `UpdateBanner`
// component works unchanged, plus a tiny `zofNeutralUpdateOverlay` used only to
// report the card's height back to the shell so it can size the window.

"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("zofNeutralDesktop", {
  kind: "electron",
  updates: {
    getConfig: () => ipcRenderer.invoke("zof-neutral:overlay-get-update-config"),
    getStatus: () => ipcRenderer.invoke("zof-neutral:overlay-get-update-status"),
    check: () => ipcRenderer.invoke("zof-neutral:overlay-update-check"),
    download: () => ipcRenderer.invoke("zof-neutral:overlay-update-download"),
    installNow: () => ipcRenderer.invoke("zof-neutral:overlay-update-install"),
    setConfig: (patch) => ipcRenderer.invoke("zof-neutral:overlay-set-update-config", patch),
    onStatus: (callback) => {
      // Reuse the shell's existing broadcast (sent to every window).
      const listener = (_event, status) => callback(status);
      ipcRenderer.on("zof-neutral:update-status", listener);
      return () => ipcRenderer.removeListener("zof-neutral:update-status", listener);
    },
  },
});

contextBridge.exposeInMainWorld("zofNeutralUpdateOverlay", {
  /** Report the rendered card height (px) so the shell can size/show/hide the
   *  transparent overlay window. 0 means nothing to show — the shell hides it. */
  reportHeight: (height) =>
    ipcRenderer.send("zof-neutral:overlay-height", Math.max(0, Math.ceil(height))),
  /** Subscribe to OS/app appearance changes so the card can restyle live. */
  onTheme: (callback) => {
    const listener = (_event, theme) => callback(theme);
    ipcRenderer.on("zof-neutral:overlay-theme", listener);
    return () => ipcRenderer.removeListener("zof-neutral:overlay-theme", listener);
  },
});
