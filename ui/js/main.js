import {
  apiFetch,
  copyText,
  el,
  formatApiError,
  getToken,
  hub,
  openModal,
  plural,
  resetAuthTokenVisibility,
  setDialogAlert,
  setToken,
  showBanner,
  state,
} from "./core.js";
import {
  openIntegrationDialog,
  performRemoveDevice,
  renderDevices,
  renderHealth,
  renderTelemetryStrip,
  syncWarmPips,
} from "./devices.js";
import {
  openEditDeviceDialog,
  openHomeKitPairDialog,
  openSetupDialog,
  renderScanResults,
  runScan,
} from "./scanner.js";
import { openStudioDialog } from "./studio.js";
import { renderAutomations } from "./automation.js";

// --- Targeted Refreshes & Initial Bootstrap ---
const refreshDevicesAndDrivers = async () => {
  const [drvData, devData] = await Promise.all([
    apiFetch("/drivers", {}, { suppressAuthModal: true }),
    apiFetch("/devices", {}, { suppressAuthModal: true }),
  ]);
  state.drivers = drvData.drivers || [];
  state.driverMap = new Map(state.drivers.map((d) => [d.id, d]));
  state.devices = devData.devices || {};
  renderHealth();
  renderDevices();
};

const refreshAutomations = async () => {
  const [scData, shData] = await Promise.all([
    apiFetch("/scenes", {}, { suppressAuthModal: true }),
    apiFetch("/schedules", {}, { suppressAuthModal: true }),
  ]);
  state.scenes = scData.scenes || {};
  state.schedules = shData.schedules || {};
  renderAutomations();
};

const refreshWebhooks = async () => {
  const whData = await apiFetch("/webhooks", {}, { suppressAuthModal: true });
  state.webhooks = whData.webhooks || {};
};

// --- Theme Toggle (modern-web-guidance: dark-mode-toggle, two-state override vs system) ---
const THEME_KEY = "dieengs-color-scheme";
const systemPrefersDark = () =>
  typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: dark)").matches;

const getStoredTheme = () => {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    return saved === "light" || saved === "dark" ? saved : null;
  } catch {
    return null;
  }
};

const getEffectiveTheme = () => getStoredTheme() || (systemPrefersDark() ? "dark" : "light");

const syncThemeUi = (stored = getStoredTheme()) => {
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) {
    meta.content = stored || "light dark";
  }
  const effective = stored || (systemPrefersDark() ? "dark" : "light");
  const nextLabel = effective === "dark" ? "Switch to light mode" : "Switch to dark mode";
  const btn = document.getElementById("btn-theme-toggle");
  if (btn) {
    btn.title = nextLabel;
    btn.setAttribute("aria-label", nextLabel);
  }
};

const toggleTheme = () => {
  const target = getEffectiveTheme() === "dark" ? "light" : "dark";
  const matchesSystem = target === (systemPrefersDark() ? "dark" : "light");
  try {
    if (matchesSystem) localStorage.removeItem(THEME_KEY);
    else localStorage.setItem(THEME_KEY, target);
  } catch {
    // Ignore storage errors in private browsing
  }
  syncThemeUi(matchesSystem ? null : target);
};

const initThemeSwitcher = () => {
  syncThemeUi();
  const btn = document.getElementById("btn-theme-toggle");
  if (btn) btn.addEventListener("click", toggleTheme);
  if (typeof window.matchMedia === "function") {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => syncThemeUi());
  }
  window.addEventListener("storage", (ev) => {
    if (ev.key === THEME_KEY) {
      syncThemeUi(ev.newValue === "light" || ev.newValue === "dark" ? ev.newValue : null);
    }
  });
};
initThemeSwitcher();

Object.assign(hub, {
  refreshDevicesAndDrivers,
  refreshAutomations,
  refreshWebhooks,
  renderHealth,
  renderDevices,
  renderAutomations,
  renderScanResults,
  renderTelemetryStrip,
  syncWarmPips,
  openSetupDialog,
  openEditDeviceDialog,
  openHomeKitPairDialog,
  openStudioDialog,
  openIntegrationDialog,
  performRemoveDevice,
});

// --- Search Filter and Auth Events ---
document.getElementById("scan-filter-form").addEventListener("submit", (e) => e.preventDefault());
let filterDebounceTimer = null;
document.getElementById("scan-filter-input").addEventListener("input", (e) => {
  state.filterQuery = e.target.value || "";
  clearTimeout(filterDebounceTimer);
  filterDebounceTimer = setTimeout(renderScanResults, 100);
});

document.getElementById("btn-scan").addEventListener("click", () => void runScan());

document.getElementById("btn-open-auth").addEventListener("click", () => {
  setDialogAlert("auth-dialog-alert", "");
  document.getElementById("auth-form").reset();
  resetAuthTokenVisibility();
  document.getElementById("auth-token-input").value = getToken();
  openModal("auth-dialog");
});

document.getElementById("btn-toggle-token").addEventListener("click", (e) => {
  const btn = e.currentTarget;
  const input = document.getElementById("auth-token-input");
  const showing = btn.getAttribute("aria-pressed") === "true";
  btn.setAttribute("aria-pressed", showing ? "false" : "true");
  btn.textContent = showing ? "Show" : "Hide";
  input.type = showing ? "password" : "text";
});

document.getElementById("btn-clear-token").addEventListener("click", async () => {
  setToken("");
  state.authenticated = false;
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
  try {
    await fetch("/auth/logout", { method: "POST", credentials: "same-origin" });
  } catch {
    // Ignore network errors during sign-out
  }
  document.getElementById("auth-token-input").value = "";
  document.getElementById("auth-dialog").close();
  state.devices = {};
  state.webhooks = {};
  state.scenes = {};
  state.schedules = {};
  state.scannedDevices = [];
  renderHealth();
  renderDevices();
  renderAutomations();
  renderScanResults();
});

document.getElementById("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setDialogAlert("auth-dialog-alert", "");
  const form = e.currentTarget;
  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }
  const candidate = document.getElementById("auth-token-input").value.trim();
  const remember = Boolean(document.getElementById("auth-remember")?.checked);
  const submitBtn = document.getElementById("auth-submit-btn");
  submitBtn.disabled = true;
  try {
    const loginResp = await fetch("/auth/login", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: candidate, remember }),
    });
    if (!loginResp.ok) {
      const errData = await loginResp.json().catch(() => ({}));
      throw new Error(formatApiError(errData, loginResp.status));
    }
    setToken("");
    state.authenticated = true;
    document.getElementById("auth-token-input").value = "";
    document.getElementById("auth-dialog").close();
    await loadCoreData();
  } catch (err) {
    setDialogAlert("auth-dialog-alert", err.message || "Invalid API key.");
  } finally {
    submitBtn.disabled = false;
  }
});

// --- Diagnostics Modal ---
let lastDiagReport = "";
const loadDiagnostics = async () => {
  const grid = document.getElementById("diag-stats-grid");
  const warnsEl = document.getElementById("diag-warnings");
  const codeEl = document.getElementById("diag-json-code");
  codeEl.textContent = "Loading...";
  try {
    const data = await apiFetch("/diagnostics");
    lastDiagReport = JSON.stringify(data, null, 2);
    codeEl.textContent = lastDiagReport;
    const warns = Array.isArray(data.warnings) ? data.warnings : [];
    if (warns.length > 0) {
      warnsEl.textContent = warns.join(" ");
      warnsEl.hidden = false;
    } else {
      warnsEl.hidden = true;
    }
    const stats = data.ble_stats || {};
    const env = data.ble_environment || {};
    grid.replaceChildren(
      el("div", { className: "diag-stat" }, [el("span", { textContent: "Version" }), el("span", { textContent: `v${data.version || "0.2.1"}` })]),
      el("div", { className: "diag-stat" }, [el("span", { textContent: "Backend" }), el("span", { textContent: `${env.backend || "bleak"} (${env.platform || "unknown"})` })]),
      el("div", { className: "diag-stat" }, [el("span", { textContent: "Warm hits / Cold" }), el("span", { textContent: `${stats.warm_hits || 0} / ${stats.cold_connects || 0}` })]),
      el("div", { className: "diag-stat" }, [el("span", { textContent: "Uptime" }), el("span", { textContent: `${Math.round(stats.uptime_s || 0)} s` })])
    );
  } catch (err) {
    codeEl.textContent = err.message;
  }
};

document.getElementById("btn-open-diag").addEventListener("click", () => {
  openModal("diagnostics-dialog");
  void loadDiagnostics();
});
document.getElementById("btn-refresh-diag").addEventListener("click", () => void loadDiagnostics());
document.getElementById("btn-copy-diag").addEventListener("click", async (e) => {
  if (!lastDiagReport) return;
  const btn = e.currentTarget;
  const ok = await copyText(lastDiagReport);
  btn.textContent = ok ? "Copied" : "Copy failed";
  setTimeout(() => { btn.textContent = "Copy report"; }, 1500);
});

const connectLiveEvents = () => {
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
  if (typeof EventSource === "undefined") return;
  const es = new EventSource("/events");
  es.addEventListener("command", (ev) => {
    try {
      const payload = JSON.parse(ev.data);
      if (payload.ble_stats && state.health) {
        state.health.ble_stats = payload.ble_stats;
        renderTelemetryStrip();
        syncWarmPips();
      }
    } catch {
      // Ignore malformed event
    }
  });
  es.addEventListener("stats", (ev) => {
    try {
      const payload = JSON.parse(ev.data);
      if (payload.ble_stats && state.health) {
        state.health.ble_stats = payload.ble_stats;
        renderTelemetryStrip();
        syncWarmPips();
      }
    } catch {
      // Ignore malformed event
    }
  });
  es.onerror = () => {
    // EventSource auto-reconnects; stay silent on transient restarts
  };
  state.sse = es;
};

const loadCoreData = async () => {
  if (state.pendingFragmentToken) {
    const rawTok = state.pendingFragmentToken;
    state.pendingFragmentToken = "";
    try {
      const loginResp = await fetch("/auth/login", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: rawTok, remember: true }),
      });
      if (loginResp.ok) {
        state.authenticated = true;
        setToken("");
      } else {
        setToken(rawTok);
      }
    } catch {
      setToken(rawTok);
    }
  }

  try {
    const boot = await apiFetch("/bootstrap", {}, { suppressAuthModal: true });
    state.health = boot.health || null;
    state.authenticated = true;
    state.drivers = boot.drivers || [];
    state.driverMap = new Map(state.drivers.map((d) => [d.id, d]));
    state.devices = boot.devices || {};
    state.webhooks = boot.webhooks || {};
    state.scenes = boot.scenes || {};
    state.schedules = boot.schedules || {};
    if (boot.cached_scan && Array.isArray(boot.cached_scan.devices) && state.scannedDevices.length === 0) {
      state.scannedDevices = boot.cached_scan.devices;
      const summary = document.getElementById("scan-summary");
      if (summary && boot.cached_scan.devices.length > 0) {
        summary.textContent = `Cached scan (${boot.cached_scan.age_s}s ago) · ${plural(boot.cached_scan.devices.length, "device")}`;
      }
    }
    renderHealth();
    renderDevices();
    renderAutomations();
    renderScanResults();
    connectLiveEvents();
    return;
  } catch (err) {
    try {
      const healthResp = await fetch("/health", { credentials: "same-origin" });
      state.health = await healthResp.json();
    } catch {
      state.health = null;
    }
    renderHealth();
    renderDevices();
    renderAutomations();
    if (state.health && state.health.auth_required) {
      setToken("");
      state.authenticated = false;
      renderHealth();
      setDialogAlert("auth-dialog-alert", "");
      openModal("auth-dialog");
    } else {
      showBanner(err.message, "error");
    }
  }
};

hub.loadCoreData = loadCoreData;
void loadCoreData();
