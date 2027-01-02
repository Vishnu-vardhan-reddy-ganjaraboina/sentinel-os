"use strict";

const title = document.querySelector("#view-title");
const response = document.querySelector("#response");
const commandInput = document.querySelector("#command-input");
const homeSections = [...document.querySelectorAll("[data-home-only]")];
const detail = document.querySelector("#view-detail");
const desktopBridge = window.sentinelDesktop;
const authPanel = document.querySelector("#desktop-auth");
const authStatus = document.querySelector("#desktop-auth-status");
let authenticated = false;
let commandInFlight = false;

async function authenticatedDesktopRequest(method, path, body) {
  if (!authenticated || !desktopBridge || typeof desktopBridge.request !== "function") {
    throw new Error("Sign in through the trusted desktop host first.");
  }
  const result = await desktopBridge.request({
    method,
    path,
    ...(body === undefined ? {} : { body })
  });
  if (!result || typeof result !== "object" ||
      !Number.isInteger(result.status_code)) {
    throw new Error("Desktop service returned an invalid response.");
  }
  if (result.status_code < 200 || result.status_code >= 300) {
    throw new Error(result.status_code === 401
      ? "Desktop session expired. Re-authenticate in the trusted host."
      : "Desktop request was rejected.");
  }
  return result.body && typeof result.body === "object"
    ? result.body.data
    : null;
}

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

const memoryControls = document.querySelector("#memory-controls");
const memoryResults = document.querySelector("#memory-results");
const memoryStatus = document.querySelector("#memory-status");
const memorySearch = document.querySelector("#memory-search");
let memoryRequestInFlight = false;

function renderMemoryEntries(entries) {
  memoryResults.replaceChildren();
  if (!Array.isArray(entries)) throw new Error("Memory service returned invalid entries.");
  if (entries.length === 0) {
    const empty = document.createElement("li");
    empty.textContent = "No memories found for this search.";
    memoryResults.append(empty);
    return;
  }
  for (const entry of entries) {
    if (
      !entry || typeof entry.id !== "string" ||
      !entry.content || typeof entry.content !== "object" ||
      Array.isArray(entry.content)
    ) {
      throw new Error("Memory service returned an invalid entry.");
    }
    const item = document.createElement("li");
    const label = document.createElement("span");
    const content = document.createElement("b");
    const edit = document.createElement("button");
    const remove = document.createElement("button");
    label.textContent = entry.id;
    const value = typeof entry.content.text === "string"
      ? entry.content.text
      : JSON.stringify(entry.content);
    content.textContent = value.slice(0, 1000);
    edit.type = "button";
    edit.textContent = "Edit";
    edit.addEventListener("click", () => {
      document.querySelector("#memory-id").value = entry.id;
      document.querySelector("#memory-content").value = JSON.stringify(entry.content, null, 2);
      document.querySelector("#memory-importance").value = entry.importance;
      document.querySelector("#memory-type").value = entry.memory_type;
      memoryStatus.textContent = "Editing " + entry.id + ". Save to update it.";
      document.querySelector("#memory-id").focus();
    });
    remove.type = "button";
    remove.textContent = "Delete";
    remove.addEventListener("click", async () => {
      if (memoryRequestInFlight) return;
      if (!window.confirm("Delete memory " + entry.id + " for this account?")) return;
      memoryRequestInFlight = true;
      let deleted = false;
      try {
        await authenticatedDesktopRequest(
          "POST", "/v1/desktop/memory/delete", { id: entry.id }
        );
        memoryStatus.textContent = "Memory deleted.";
        deleted = true;
      } catch (error) {
        memoryStatus.textContent = error instanceof Error ? error.message : "Memory delete failed.";
      } finally {
        memoryRequestInFlight = false;
      }
      if (deleted) await loadOwnerMemory(memorySearch.value.trim());
    });
    item.append(label, content, edit, remove);
    memoryResults.append(item);
  }
}

async function loadOwnerMemory(keyword = "") {
  if (memoryRequestInFlight) return;
  if (!desktopBridge || typeof desktopBridge.request !== "function") {
    memoryStatus.textContent = "Memory requires the trusted desktop host.";
    return;
  }
  memoryRequestInFlight = true;
  memoryStatus.textContent = "Loading owner-scoped memory…";
  try {
    const data = keyword
      ? await authenticatedDesktopRequest(
          "POST", "/v1/desktop/memory/search", { keyword }
        )
      : await authenticatedDesktopRequest("GET", "/v1/desktop/memory");
    renderMemoryEntries(data?.memories);
    memoryStatus.textContent = "Showing " + data.memories.length + " memory item(s) for the authenticated owner.";
  } catch (error) {
    memoryStatus.textContent = error instanceof Error
      ? error.message
      : "Unable to load memory.";
  } finally {
    memoryRequestInFlight = false;
  }
}

const memoryEditor = document.querySelector("#memory-editor");
memoryEditor?.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (memoryRequestInFlight) return;
  const id = document.querySelector("#memory-id").value.trim();
  const contentText = document.querySelector("#memory-content").value;
  const importance = Number(document.querySelector("#memory-importance").value);
  const memoryType = document.querySelector("#memory-type").value;
  let content;
  try {
    content = JSON.parse(contentText);
  } catch {
    memoryStatus.textContent = "Memory content must be valid JSON.";
    return;
  }
  if (!content || typeof content !== "object" || Array.isArray(content)) {
    memoryStatus.textContent = "Memory content must be a JSON object.";
    return;
  }
  if (!Number.isInteger(importance) || importance < 0 || importance > 10) {
    memoryStatus.textContent = "Importance must be between 0 and 10.";
    return;
  }
  memoryRequestInFlight = true;
  memoryStatus.textContent = "Saving owner-scoped memory…";
  let saved = false;
  try {
    await authenticatedDesktopRequest("POST", "/v1/desktop/memory/upsert", {
      id, content, importance, memory_type: memoryType
    });
    memoryStatus.textContent = "Memory saved.";
    saved = true;
  } catch (error) {
    memoryStatus.textContent = error instanceof Error ? error.message : "Memory save failed.";
  } finally {
    memoryRequestInFlight = false;
  }
  if (saved) await loadOwnerMemory(memorySearch.value.trim());
});

document.querySelector("#memory-refresh")?.addEventListener("click", () => {
  loadOwnerMemory(memorySearch.value.trim());
});
memorySearch?.addEventListener("keydown", (event) => {
  if (event.key === "Enter") loadOwnerMemory(memorySearch.value.trim());
});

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
  if (memoryControls) {
    memoryControls.hidden = name !== "memory" || !authenticated;
    if (name === "memory" && authenticated) loadOwnerMemory(memorySearch.value.trim());
  }
  response.textContent = authenticated
    ? (name === "home" ? "Authenticated local Sentinel session." : "Sentinel — " + view.description)
    : "Sign in to the trusted local Sentinel host to enable services.";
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

async function submitCommand() {
  const value = commandInput.value.trim();
  if (!value) {
    response.textContent = "Enter a command first.";
    commandInput.focus();
    return;
  }
  if (commandInFlight) return;
  if (!desktopBridge || typeof desktopBridge.request !== "function") {
    response.textContent =
      "Not sent: the trusted native desktop bridge is unavailable. Your text remains local.";
    return;
  }

  commandInFlight = true;
  commandInput.disabled = true;
  document.querySelector("#send-command").disabled = true;
  response.textContent = "Sending your request to the authenticated local agent service…";
  try {
    const data = await authenticatedDesktopRequest(
      "POST",
      "/v1/desktop/agent/run",
      {
        goal_id: crypto.randomUUID(),
        description: value,
        max_iterations: 3,
        max_actions: 5
      }
    );
    if (!data || typeof data.state !== "string") {
      throw new Error("Agent service returned an invalid result.");
    }
    response.textContent = data.error
      ? "Agent " + data.state + ": " + data.error
      : "Agent " + data.state + ". Completed " +
        data.actions_used + " bounded action(s).";
    commandInput.value = "";
  } catch (error) {
    response.textContent = error instanceof Error
      ? error.message
      : "The authenticated agent request failed.";
  } finally {
    commandInFlight = false;
    commandInput.disabled = false;
    document.querySelector("#send-command").disabled = false;
  }
}
document.querySelector("#send-command").addEventListener("click", submitCommand);
commandInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") submitCommand();
});

const microphoneButton = document.querySelector("#microphone-button");
const languageSelect = document.querySelector("#voice-language");
let microphoneStream = null;
let mediaRecorder = null;
let recordingChunks = [];
let recordingTimeout = null;

function stopMicrophoneTracks() {
  if (recordingTimeout !== null) {
    window.clearTimeout(recordingTimeout);
    recordingTimeout = null;
  }
  if (mediaRecorder && mediaRecorder.state !== "inactive") {
    mediaRecorder.stop();
  }
  if (microphoneStream) {
    microphoneStream.getTracks().forEach((track) => track.stop());
    microphoneStream = null;
  }
  microphoneButton.textContent = "🎙";
  microphoneButton.setAttribute("aria-label", "Start voice input");
}

async function startVoiceCapture() {
  if (!desktopBridge || typeof desktopBridge.request !== "function") {
    response.textContent = "Voice requires the trusted desktop host.";
    return;
  }
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    response.textContent = "This platform does not expose a supported microphone recorder.";
    return;
  }
  if (microphoneStream) {
    stopMicrophoneTracks();
    return;
  }
  try {
    microphoneStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true },
      video: false
    });
    const preferred = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4"];
    const mimeType = preferred.find((type) => MediaRecorder.isTypeSupported(type));
    mediaRecorder = mimeType
      ? new MediaRecorder(microphoneStream, { mimeType })
      : new MediaRecorder(microphoneStream);
    recordingChunks = [];
    mediaRecorder.addEventListener("dataavailable", (event) => {
      if (event.data && event.data.size > 0) recordingChunks.push(event.data);
    });
    mediaRecorder.addEventListener("stop", async () => {
      const blob = new Blob(recordingChunks, {
        type: mediaRecorder.mimeType || "application/octet-stream"
      });
      recordingChunks = [];
      stopMicrophoneTracks();
      if (!blob.size || blob.size > 10 * 1024 * 1024) {
        response.textContent = "Recording was empty or exceeded the audio size limit.";
        return;
      }
      response.textContent = "Converting microphone audio to bounded PCM WAV…";
      try {
        const wavBytes = await convertRecordingToWav(blob);
        const audioBase64 = bytesToBase64(wavBytes);
        response.textContent = "Sending recorded audio to the authenticated local speech provider…";
        const data = await authenticatedDesktopRequest(
          "POST",
          "/v1/desktop/voice/transcribe",
          { language: languageSelect.value, audio_base64: audioBase64 }
        );
        if (!data || typeof data.text !== "string") {
          throw new Error("Speech provider returned an invalid transcript.");
        }
        commandInput.value = data.text;
        response.textContent = "Transcription complete (" +
          (data.language || languageSelect.value) + "). Review the text and submit it to the agent.";
        commandInput.focus();
      } catch (error) {
        response.textContent = error instanceof Error
          ? error.message
          : "Speech transcription failed.";
      }
    }, { once: true });
    mediaRecorder.start();
    microphoneButton.textContent = "■";
    microphoneButton.setAttribute("aria-label", "Stop voice input");
    response.textContent = "Microphone is active. Select Stop when you have finished speaking.";
    recordingTimeout = window.setTimeout(stopMicrophoneTracks, 60_000);
  } catch (error) {
    stopMicrophoneTracks();
    response.textContent = error instanceof Error
      ? "Microphone unavailable: " + error.message
      : "Microphone permission was denied or unavailable.";
  }
}

if (microphoneButton && languageSelect) {
  microphoneButton.addEventListener("click", startVoiceCapture);
  window.addEventListener("pagehide", stopMicrophoneTracks);
}

async function convertRecordingToWav(blob) {
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioContextClass) throw new Error("Audio decoding is unavailable.");
  const context = new AudioContextClass();
  try {
    const decoded = await context.decodeAudioData(await blob.arrayBuffer());
    const sampleRate = 16000;
    const frameCount = Math.ceil(decoded.duration * sampleRate);
    if (frameCount <= 0 || frameCount > sampleRate * 60) {
      throw new Error("Recording exceeds the 60-second voice limit.");
    }
    const offline = new OfflineAudioContext(1, frameCount, sampleRate);
    const source = offline.createBufferSource();
    source.buffer = decoded;
    source.connect(offline.destination);
    source.start(0);
    const rendered = await offline.startRendering();
    const samples = rendered.getChannelData(0);
    const bytes = new Uint8Array(44 + samples.length * 2);
    const view = new DataView(bytes.buffer);
    const writeText = (offset, value) => {
      for (let i = 0; i < value.length; i += 1) {
        view.setUint8(offset + i, value.charCodeAt(i));
      }
    };
    writeText(0, "RIFF");
    view.setUint32(4, 36 + samples.length * 2, true);
    writeText(8, "WAVE");
    writeText(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeText(36, "data");
    view.setUint32(40, samples.length * 2, true);
    for (let i = 0; i < samples.length; i += 1) {
      const sample = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(44 + i * 2, sample < 0 ? sample * 32768 : sample * 32767, true);
    }
    return bytes;
  } finally {
    await context.close();
  }
}

function bytesToBase64(bytes) {
  let binary = "";
  const chunkSize = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

async function readResponseAloud() {
  const textToSpeak = response.textContent.trim();
  if (!textToSpeak || !desktopBridge || typeof desktopBridge.request !== "function") {
    response.textContent = "Speech output requires an authenticated desktop service.";
    return;
  }
  const button = document.querySelector("#speak-button");
  button.disabled = true;
  try {
    const data = await authenticatedDesktopRequest(
      "POST",
      "/v1/desktop/voice/synthesize",
      { language: languageSelect.value, text: textToSpeak.slice(0, 8000) }
    );
    if (!data || typeof data.audio_base64 !== "string") {
      throw new Error("Speech provider returned invalid audio.");
    }
    const binary = atob(data.audio_base64);
    const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
    const audio = new Audio(URL.createObjectURL(new Blob([bytes], { type: "audio/wav" })));
    audio.addEventListener("ended", () => URL.revokeObjectURL(audio.src), { once: true });
    audio.addEventListener("error", () => URL.revokeObjectURL(audio.src), { once: true });
    await audio.play();
  } catch (error) {
    response.textContent = error instanceof Error
      ? error.message
      : "Speech output failed.";
  } finally {
    button.disabled = false;
  }
}
document.querySelector("#speak-button")?.addEventListener("click", readResponseAloud);

const loginForm = document.querySelector("#desktop-login");
const commandPanel = document.querySelector("#command-panel");
function setAuthenticated(value) {
  authenticated = value;
  authPanel.hidden = value;
  commandPanel.hidden = !value;
  homeSections.forEach((section) => { section.hidden = !value; });
  if (memoryControls) memoryControls.hidden = true;
  document.querySelectorAll("[data-view]").forEach((item) => { item.disabled = !value; });
  if (value) activateView(location.hash.slice(1) || "home", false);
}
loginForm?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = loginForm.querySelector("button");
  button.disabled = true;
  authStatus.textContent = "Authenticating with local Sentinel…";
  try {
    const result = await desktopBridge.login(
      document.querySelector("#desktop-username").value,
      document.querySelector("#desktop-password").value
    );
    document.querySelector("#desktop-password").value = "";
    authStatus.textContent = "Authenticated. Session expires " + result.expiresAt + ".";
    setAuthenticated(true);
  } catch (error) {
    authStatus.textContent = error instanceof Error ? error.message : "Sign-in failed.";
  } finally { button.disabled = false; }
});
document.querySelector("#desktop-logout")?.addEventListener("click", async () => {
  try {
    await desktopBridge.logout();
    setAuthenticated(false);
    authStatus.textContent = "Signed out.";
  } catch {
    authStatus.textContent = "Sign-out could not be confirmed; close the application.";
  }
});
desktopBridge?.status?.().then(async (state) => {
  if (!state.signedIn) { setAuthenticated(false); return; }
  try {
    await authenticatedDesktopRequest("GET", "/v1/desktop/navigation");
    setAuthenticated(true);
    authStatus.textContent = "Restored authenticated session.";
  } catch {
    await desktopBridge.logout().catch(() => {});
    setAuthenticated(false);
    authStatus.textContent = "Previous session expired. Sign in again.";
  }
}).catch(() => { setAuthenticated(false); });

function updateClock() {
  document.querySelector("#clock").textContent = new Date().toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit"
  });
}
updateClock();
window.setInterval(updateClock, 30000);
activateView(location.hash.slice(1) || "home", false);
