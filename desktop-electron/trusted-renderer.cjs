"use strict";

function requireTrustedRenderer(event, expectedWebContents, expectedUrl) {
  if (!event || !expectedWebContents || !expectedUrl) {
    throw new Error("Trusted renderer context is unavailable.");
  }
  if (event.sender !== expectedWebContents) {
    throw new Error("IPC sender is not the Sentinel desktop window.");
  }
  if (!event.senderFrame || event.senderFrame !== expectedWebContents.mainFrame) {
    throw new Error("IPC is restricted to the trusted main frame.");
  }
  if (event.senderFrame.url !== expectedUrl) {
    throw new Error("IPC sender origin is not trusted.");
  }
  return true;
}

module.exports = { requireTrustedRenderer };
