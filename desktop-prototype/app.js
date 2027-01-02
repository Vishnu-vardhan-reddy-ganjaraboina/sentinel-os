"use strict";

const title = document.querySelector("#view-title");
const response = document.querySelector("#response");
const commandInput = document.querySelector("#command-input");
const homeSections = [...document.querySelectorAll("[data-home-only]")];
const detail = document.querySelector("#view-detail");

const views = {
  home: { title: "Welcome back.", description: "Your Sentinel workspace. Live services are not connected in this preview." },
  chat: { title: "AI Assistant", description: "The conversation workspace will connect to Sentinel's reasoning runtime. Chat requests are disabled until an authenticated local service is configured." },
  voice: { title: "Voice interface", description: "Microphone capture and speech output are not active. Voice permissions and platform adapters must be connected before use." },
  agents: { title: "AI Agents", description: "Agent registry, task plans, approvals and execution history will appear here after runtime integration." },
  automation: { title: "Automation", description: "Create and review workflows here after the policy-controlled automation service is connected." },
  memory: { title: "Memory", description: "Memory search, ownership, export and restore controls will be connected to the Sentinel memory service." },
  files: { title: "Files & Storage", description: "Storage health and file operations are unavailable until the local storage API is connected." },
  plugins: { title: "Apps & Plugins", description: "Review installed integrations, permissions and plugin status after the plugin manager is connected." },
  security: { title: "Security Center", description: "Security events, policy decisions and audit records will be shown only when supplied by the trusted Sentinel security service." },
  monitor: { title: "System Monitor", description: "CPU, memory, storage and process metrics are unavailable in this static preview." },
  accessibility: { title: "Accessibility", description: "Accessibility preferences and assistive technology integrations will be managed here." },
  settings: { title: "Settings", description: "Desktop preferences and trusted local service configuration will be managed here." }
};


// The native desktop host injects this narrow bridge from its trusted preload.
// Bearer credentials remain in the host process and are never exposed to DOM JS.
const desktopBridge = window.sentinelDesktop;
let backendConnected = false;

async function bridgeRequest(method, path, body) {
  if (!desktopBridge || typeof desktopBridge.request !== "function") {
    throw new Error("Authenticated desktop service is unavailable.");
  }
  const result = await desktopBridge.request({
    method,
    path,
    ...(body === undefined ? {} : { body })
  });
  if (!result || typeof result !== "object" || !Number.isInteger(result.status_code)) {
    throw new Error("Desktop service returned an invalid response.");
  }
  if (result.status_code < 200 || result.status_code >= 300) {
    throw new Error(result.status_code === 401
      ? "Desktop session expired. Re-authenticate in the trusted host."
      : "Desktop request was rejected.");
  }
  return result.body && typeof result.body === "object" ? result.body.data : null;
}

async function refreshDesktopState() {
  if (!desktopBridge || typeof desktopBridge.request !== "function") return;
  try {
    const data = await bridgeRequest("GET", "/v1/desktop/navigation");
    if (data && typeof data.active_view === "string" && Object.hasOwn(views, data.active_view)) {
      backendConnected = true;
      activateView(data.active_view, false, false);
      response.textContent = "Connected to Sentinel's authenticated local desktop service.";
      const pill = document.querySelector(".preview-pill");
      if (pill) pill.textContent = "LOCAL SERVICE";
    }
  } catch (_error) {
    backendConnected = false;
    response.textContent = "Local service unavailable. No command was sent.";
  }
}

function activateView(name, updateHistory = true, syncBackend = true) {
  if (!Object.hasOwn(views, name)) name = "home";
  const view = views[name];
  title.textContent = view.title;
  document.querySelectorAll("[data-view]").forEach((item) => {
    const selected = item.dataset.view === name;
    if (item.classList.contains("nav-item")) {
      item.classList.toggle("active", selected);
      if (selected) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    }
  });
  homeSections.forEach((section) => { section.hidden = name !== "home"; });
  detail.hidden = name === "home";
  if (name !== "home") {
    detail.querySelector("h2").textContent = view.title;
    detail.querySelector("p").textContent = view.description;
  }
  response.textContent = name === "home"
    ? "Preview mode — no AI service, microphone, privileged action or system telemetry is connected."
    : "Preview screen — " + view.description;
  if (updateHistory && location.hash !== "#" + name) history.pushState({ view: name }, "", "#" + name);
  if (syncBackend && backendConnected) {
    bridgeRequest("POST", "/v1/desktop/navigation", { view: name }).catch(() => {
      backendConnected = false;
      response.textContent = "Local service connection lost. Navigation is local-only until reconnected.";
    });
  }
}

document.querySelectorAll("[data-view]").forEach((item) => {
  item.addEventListener("click", () => activateView(item.dataset.view));
});
window.addEventListener("popstate", () => activateView(location.hash.slice(1) || "home", false));

document.addEventListener("keydown", (event) => {
  if (event.altKey && event.key === "ArrowLeft") {
    event.preventDefault();
    history.back();
  } else if (event.altKey && event.key === "ArrowRight") {
    event.preventDefault();
    history.forward();
  } else if (event.key === "Escape" && !detail.hidden) {
    activateView("home");
  }
});

function submitCommand() {
  const value = commandInput.value.trim();
  if (!value) {
    response.textContent = "Enter a command to preview it locally.";
    commandInput.focus();
    return;
  }
  response.textContent = backendConnected
    ? "The desktop navigation service is connected, but the AI command endpoint is not enabled. Your command was not sent."
    : "Not sent: Sentinel's authenticated local service is not connected. Your text remains in this browser.";
  commandInput.value = "";
}
document.querySelector("#send-command").addEventListener("click", submitCommand);
commandInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") submitCommand();
});

function updateClock() {
  document.querySelector("#clock").textContent = new Date().toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit"
  });
}
updateClock();
window.setInterval(updateClock, 30000);
activateView(location.hash.slice(1) || "home", false, false);
void refreshDesktopState();
