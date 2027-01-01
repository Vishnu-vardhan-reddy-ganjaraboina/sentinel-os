"use strict";
const status = document.querySelector("#status");
const login = document.querySelector("#login");
login.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = login.querySelector("button");
  button.disabled = true;
  try {
    const result = await window.sentinelDesktop.login(
      document.querySelector("#username").value,
      document.querySelector("#password").value
    );
    document.querySelector("#password").value = "";
    status.textContent = "Signed in. Session expires " + result.expiresAt + ".";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Sign-in failed.";
  } finally { button.disabled = false; }
});
document.querySelector("#logout").addEventListener("click", async () => {
  try {
    await window.sentinelDesktop.logout();
    status.textContent = "Signed out. Local session revoked.";
  } catch { status.textContent = "Sign-out failed; close the app to clear the local session."; }
});
window.sentinelDesktop.status().then((result) => {
  if (result.signedIn) status.textContent = "Stored session available. Session is revalidated on first request.";
  else status.textContent = "Sign in through the authenticated local Sentinel host.";
});
