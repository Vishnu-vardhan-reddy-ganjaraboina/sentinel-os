"use strict";

const ALLOWED_HOST_ENV = Object.freeze([
  "PATH",
  "SYSTEMROOT",
  "WINDIR",
  "TEMP",
  "TMP",
  "HOME",
  "USERPROFILE",
  "APPDATA",
  "LOCALAPPDATA",
  "HOMEDRIVE",
  "HOMEPATH",
  "PROGRAMDATA",
  "LANG",
  "LC_ALL"
]);

function createHostEnvironment(source, endpoint) {
  if (!source || typeof source !== "object" || Array.isArray(source)) {
    throw new TypeError("Host environment source must be an object.");
  }
  if (typeof endpoint !== "string" || endpoint.length === 0) {
    throw new TypeError("Sentinel desktop endpoint must be a non-empty string.");
  }
  const environment = {};
  for (const key of ALLOWED_HOST_ENV) {
    if (typeof source[key] === "string" && source[key].length > 0) {
      environment[key] = source[key];
    }
  }
  environment.SENTINEL_DESKTOP_ENDPOINT = endpoint;
  return environment;
}

module.exports = { createHostEnvironment };
