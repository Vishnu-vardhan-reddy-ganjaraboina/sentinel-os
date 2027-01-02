"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { createHostEnvironment } = require("../host-environment.cjs");

test("passes only the explicit host environment allowlist", () => {
  const environment = createHostEnvironment({
    PATH: "/usr/bin",
    HOME: "/home/sentinel",
    SYSTEMROOT: "C:\\Windows",
    SENTINEL_API_KEY: "must-not-leak",
    AWS_SECRET_ACCESS_KEY: "must-not-leak",
    GITHUB_TOKEN: "must-not-leak",
    NODE_OPTIONS: "--require attacker.js"
  }, "/run/user/1000/sentinel.sock");
  assert.deepEqual(environment, {
    PATH: "/usr/bin",
    HOME: "/home/sentinel",
    SYSTEMROOT: "C:\\Windows",
    SENTINEL_DESKTOP_ENDPOINT: "/run/user/1000/sentinel.sock"
  });
});

test("rejects invalid environment inputs", () => {
  assert.throws(() => createHostEnvironment(null, "/tmp/sentinel.sock"), /source/);
  assert.throws(() => createHostEnvironment({}, ""), /endpoint/);
  assert.throws(() => createHostEnvironment({}, null), /endpoint/);
});
