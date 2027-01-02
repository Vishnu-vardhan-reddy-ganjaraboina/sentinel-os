"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { requireTrustedRenderer } = require("../trusted-renderer.cjs");

const trustedUrl = "file:///opt/sentinel/renderer/app.html";
function fixture() {
  const mainFrame = { url: trustedUrl };
  const webContents = { mainFrame };
  return { mainFrame, webContents, event: { sender: webContents, senderFrame: mainFrame } };
}

test("accepts only the expected main frame from the trusted window", () => {
  const f = fixture();
  assert.equal(requireTrustedRenderer(f.event, f.webContents, trustedUrl), true);
});

test("rejects a different webContents sender", () => {
  const f = fixture();
  assert.throws(() => requireTrustedRenderer({ ...f.event, sender: {} }, f.webContents, trustedUrl), /not the Sentinel desktop window/);
});

test("rejects subframes even when they use the same URL", () => {
  const f = fixture();
  assert.throws(() => requireTrustedRenderer({ ...f.event, senderFrame: { url: trustedUrl } }, f.webContents, trustedUrl), /trusted main frame/);
});

test("rejects unexpected renderer URLs", () => {
  const f = fixture();
  f.mainFrame.url = "https://attacker.invalid/";
  assert.throws(() => requireTrustedRenderer(f.event, f.webContents, trustedUrl), /origin is not trusted/);
});

test("rejects missing sender and frame metadata", () => {
  const f = fixture();
  assert.throws(() => requireTrustedRenderer(null, f.webContents, trustedUrl), /context is unavailable/);
  assert.throws(() => requireTrustedRenderer({ sender: f.webContents }, f.webContents, trustedUrl), /trusted main frame/);
});
