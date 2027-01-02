"use strict";

const { app, BrowserWindow, ipcMain, safeStorage } = require("electron");
const net = require("node:net");
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const crypto = require("node:crypto");
const { pathToFileURL } = require("node:url");
const { requireTrustedRenderer } = require("./trusted-renderer.cjs");
const { createHostEnvironment } = require("./host-environment.cjs");

const MAX_FRAME = 1024 * 1024;
let windowRef;
let sessionToken = null;
let hostProcess = null;
let hostSocket;

function socketAddress() {
  if (process.platform === "win32") return process.env.SENTINEL_PIPE_NAME || "\\\\.\\pipe\\sentinel-os";
  return process.env.SENTINEL_SOCKET_PATH ||
    path.join(app.getPath("userData"), "sentinel.sock");
}

function readToken() {
  const file = path.join(app.getPath("userData"), "session.enc");
  if (!safeStorage.isEncryptionAvailable() || !fs.existsSync(file)) return null;
  try { return safeStorage.decryptString(fs.readFileSync(file)); }
  catch { return null; }
}

function persistToken(token) {
  if (!safeStorage.isEncryptionAvailable()) {
    throw new Error("OS-backed secure storage is unavailable; session was not persisted.");
  }
  const file = path.join(app.getPath("userData"), "session.enc");
  const temporary = file + "." + crypto.randomUUID() + ".tmp";
  fs.writeFileSync(temporary, safeStorage.encryptString(token), { mode: 0o600, flag: "wx" });
  fs.renameSync(temporary, file);
}

function clearToken() {
  sessionToken = null;
  const file = path.join(app.getPath("userData"), "session.enc");
  try { fs.rmSync(file, { force: true }); } catch {}
}

function transportRequest(payload) {
  return new Promise((resolve, reject) => {
    const address = socketAddress();
    const socket = process.platform === "win32"
      ? net.createConnection(address)
      : net.createConnection({ path: address });
    const requestId = crypto.randomUUID();
    const message = {
      version: 1, request_id: requestId, type: "request",
      payload: {
        method: payload.method, path: payload.path,
        headers: payload.headers || {}, body: payload.body ?? null
      }
    };
    const json = Buffer.from(JSON.stringify(message), "utf8");
    if (!json.length || json.length > MAX_FRAME) {
      socket.destroy(); reject(new Error("IPC request exceeds frame limit.")); return;
    }
    const header = Buffer.alloc(4);
    header.writeUInt32BE(json.length);
    let buffer = Buffer.alloc(0);
    let expected = null;
    const timer = setTimeout(() => {
      socket.destroy(); reject(new Error("Sentinel local service timed out."));
    }, 10000);
    socket.on("error", (error) => { clearTimeout(timer); reject(error); });
    socket.on("data", (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      if (expected === null && buffer.length >= 4) {
        expected = buffer.readUInt32BE(0);
        if (expected < 1 || expected > MAX_FRAME) {
          clearTimeout(timer); socket.destroy(); reject(new Error("Invalid IPC frame size.")); return;
        }
      }
      if (expected !== null && buffer.length >= expected + 4) {
        clearTimeout(timer); socket.end();
        try {
          const response = JSON.parse(buffer.subarray(4, expected + 4).toString("utf8"));
          if (response.version !== 1 || response.type !== "response" ||
              response.request_id !== requestId || !response.payload ||
              !Number.isInteger(response.payload.status_code)) {
            throw new Error("Invalid local service response.");
          }
          resolve(response.payload);
        } catch (error) { reject(error); }
      }
    });
    socket.on("connect", () => socket.write(Buffer.concat([header, json])));
  });
}

async function request(method, route, body, authenticated = true) {
  const headers = {};
  if (authenticated) {
    if (!sessionToken) throw new Error("Sign in to Sentinel first.");
    headers.Authorization = "Bearer " + sessionToken;
  }
  return transportRequest({ method, path: route, headers, body });
}

function launchHost() {
  const executable = process.env.SENTINEL_HOST_EXECUTABLE;
  if (!executable) return;
  if (!path.isAbsolute(executable)) throw new Error("SENTINEL_HOST_EXECUTABLE must be an absolute path.");
  const argsText = process.env.SENTINEL_HOST_ARGS || "[]";
  const args = JSON.parse(argsText);
  if (!Array.isArray(args) || !args.every((item) => typeof item === "string")) {
    throw new Error("SENTINEL_HOST_ARGS must be a JSON string array.");
  }
  const child = spawn(executable, args, {
    shell: false, windowsHide: true, stdio: "ignore",
    env: createHostEnvironment(process.env, socketAddress())
  });
  hostProcess = child;
  child.on("error", () => {
    if (hostProcess === child) hostProcess = null;
    clearToken();
  });
  child.on("exit", () => {
    if (hostProcess === child) hostProcess = null;
    clearToken();
  });
}

function expectedRendererUrl() {
  return pathToFileURL(path.join(__dirname, "renderer", "app.html")).href;
}

function assertTrustedRenderer(event) {
  if (!windowRef) throw new Error("Sentinel desktop window is unavailable.");
  requireTrustedRenderer(event, windowRef.webContents, expectedRendererUrl());
}

function createWindow() {
  windowRef = new BrowserWindow({
    width: 1440, height: 960, minWidth: 980, minHeight: 680,
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true, nodeIntegration: false, sandbox: true
    }
  });
  windowRef.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  windowRef.webContents.on("will-navigate", (event, url) => {
    if (url !== expectedRendererUrl()) event.preventDefault();
  });
  windowRef.webContents.on("will-attach-webview", (event) => event.preventDefault());
  windowRef.loadFile(path.join(__dirname, "renderer", "app.html"));
  windowRef.on("closed", () => { windowRef = null; });
}

ipcMain.handle("sentinel:login", async (event, input) => {
  assertTrustedRenderer(event);
  if (!input || typeof input.username !== "string" ||
      typeof input.password !== "string" || input.username.length > 128 ||
      !input.password || input.password.length > 1024) {
    throw new Error("Invalid credentials.");
  }
  const result = await request("POST", "/v1/desktop/session", {
    username: input.username, password: input.password
  }, false);
  if (result.status_code !== 201 || !result.body?.data?.session_token) {
    throw new Error("Sign-in failed.");
  }
  sessionToken = result.body.data.session_token;
  try { persistToken(sessionToken); }
  catch (error) { await request("POST", "/v1/desktop/session/revoke", undefined, true).catch(() => {}); clearToken(); throw error; }
  return { signedIn: true, expiresAt: result.body.data.expires_at };
});

ipcMain.handle("sentinel:request", async (event, input) => {
  assertTrustedRenderer(event);
  if (!input || !["GET", "POST"].includes(input.method) ||
      typeof input.path !== "string" || !input.path.startsWith("/v1/desktop/") ||
      input.path.length > 256) throw new Error("Invalid desktop request.");
  return request(input.method, input.path, input.body);
});

ipcMain.handle("sentinel:logout", async (event) => {
  assertTrustedRenderer(event);
  try { if (sessionToken) await request("POST", "/v1/desktop/session/revoke"); }
  finally { clearToken(); }
  return { signedIn: false };
});

ipcMain.handle("sentinel:status", (event) => {
  assertTrustedRenderer(event);
  return ({
  signedIn: Boolean(sessionToken),
  secureStorage: safeStorage.isEncryptionAvailable(),
  hostRunning: Boolean(hostProcess)
  });
});

app.whenReady().then(() => {
  sessionToken = readToken();
  launchHost();
  createWindow();
  app.on("activate", () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
});
app.on("before-quit", () => {
  if (hostProcess && !hostProcess.killed) hostProcess.kill();
});
app.on("window-all-closed", () => { if (process.platform !== "darwin") app.quit(); });
