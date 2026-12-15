// Narrow bridge for the bundled Custom Request Headers window.

"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld(
  "zofNeutralCustomRequestHeaders",
  Object.freeze({
    /** Resolves with the saved `[{ name, value }]` list. */
    get: () => ipcRenderer.invoke("zof-neutral:custom-request-headers-get"),
    /** Resolves with `{ ok: true, headers }` or `{ ok: false, error }`. */
    save: (headers) => ipcRenderer.invoke("zof-neutral:custom-request-headers-save", headers),
    close: () => ipcRenderer.send("zof-neutral:custom-request-headers-close"),
  }),
);
