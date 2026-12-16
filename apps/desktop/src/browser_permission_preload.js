"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("zofNeutralBrowserPermission", {
  getInfo: () => ipcRenderer.invoke("zof-neutral:browser-permission-info"),
  choose: (choice) => ipcRenderer.invoke("zof-neutral:browser-permission-choose", choice),
});
