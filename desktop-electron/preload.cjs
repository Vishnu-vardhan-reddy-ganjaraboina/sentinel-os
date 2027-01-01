"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("sentinelDesktop", Object.freeze({
  login: (username, password) =>
    ipcRenderer.invoke("sentinel:login", { username, password }),
  request: (request) =>
    ipcRenderer.invoke("sentinel:request", request),
  logout: () => ipcRenderer.invoke("sentinel:logout"),
  status: () => ipcRenderer.invoke("sentinel:status")
}));
