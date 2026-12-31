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

function activateView(name, updateHistory = true) {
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
  response.textContent = "Not sent: Sentinel's authenticated AI service is not connected. Your text remains in this browser preview.";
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
activateView(location.hash.slice(1) || "home", false);
