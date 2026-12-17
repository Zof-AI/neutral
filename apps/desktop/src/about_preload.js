// Narrow bridge for the bundled About window.

"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld(
  "zofNeutralAbout",
  Object.freeze({
    getInfo: () => ipcRenderer.invoke("zof-neutral:about-get-info"),
    getDesktopUpdateStatus: () => ipcRenderer.invoke("zof-neutral:about-get-desktop-update-status"),
    checkDesktopUpdates: () => ipcRenderer.invoke("zof-neutral:about-check-desktop"),
    downloadDesktopUpdate: () => ipcRenderer.invoke("zof-neutral:about-download-desktop-update"),
    installDesktopUpdate: () => ipcRenderer.invoke("zof-neutral:about-install-desktop-update"),
    onDesktopUpdateStatus: (callback) => {
      const listener = (_event, status) => callback(status);
      ipcRenderer.on("zof-neutral:update-status", listener);
      return () => ipcRenderer.removeListener("zof-neutral:update-status", listener);
    },
    close: () => ipcRenderer.send("zof-neutral:about-close"),
  }),
);
