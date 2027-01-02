// Core state, DOM helpers, API client, dialog utilities, and deferred form validation.
export const hub = {
  loadCoreData: async () => {},
  refreshDevicesAndDrivers: async () => {},
  refreshAutomations: async () => {},
  refreshWebhooks: async () => {},
  renderHealth: () => {},
  renderDevices: () => {},
  renderAutomations: () => {},
  renderScanResults: () => {},
  renderTelemetryStrip: () => {},
  syncWarmPips: () => {},
  openSetupDialog: () => {},
  openEditDeviceDialog: () => {},
  openHomeKitPairDialog: () => {},
  openStudioDialog: () => {},
  openIntegrationDialog: () => {},
  performRemoveDevice: async () => {},
};

const TOKEN_STORAGE_KEY = "dieengs_bearer_token";
const state = {
  health: null,
  authenticated: false,
  pendingFragmentToken: "",
  sse: null,
  drivers: [],
  driverMap: new Map(),
  devices: {},
  webhooks: {},
  scenes: {},
  schedules: {},
  scannedDevices: [],
  filterQuery: "",
  pendingRemoveName: "",
  pendingRemoveMac: "",
  pendingRemoveIsHomeKit: false,
  setupEditMode: false,
  editingEntry: null,
  integrateContext: null,
};

// Capture QR or OPNsense #token=... fragment, strip immediately from URL bar, and exchange for HttpOnly cookie
if (window.location.hash && window.location.hash.startsWith("#token=")) {
  try {
    state.pendingFragmentToken = decodeURIComponent(window.location.hash.slice("#token=".length)).trim();
  } catch {
    state.pendingFragmentToken = "";
  }
  history.replaceState(null, "", window.location.pathname + window.location.search);
}

const resetAuthTokenVisibility = () => {
  const input = document.getElementById("auth-token-input");
  const btn = document.getElementById("btn-toggle-token");
  if (input) input.type = "password";
  if (btn) {
    btn.setAttribute("aria-pressed", "false");
    btn.textContent = "Show";
  }
};

const openModal = (dialogOrId) => {
  const dlg = typeof dialogOrId === "string" ? document.getElementById(dialogOrId) : dialogOrId;
  if (dlg && !dlg.open) {
    dlg.showModal();
  }
};

// --- Light-dismiss fallback for browsers without <dialog closedby> ---
if (!("closedBy" in HTMLDialogElement.prototype)) {
  const isOutsideRect = (event, dialog) => {
    const rect = dialog.getBoundingClientRect();
    return (
      event.clientX < rect.left ||
      event.clientX > rect.right ||
      event.clientY < rect.top ||
      event.clientY > rect.bottom
    );
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => {
      pressedOutside = e.target === dialog && isOutsideRect(e, dialog);
    });
    dialog.addEventListener("click", (e) => {
      if (e.target !== dialog) return;
      if (pressedOutside && isOutsideRect(e, dialog)) {
        dialog.close();
      }
    });
  }
}

// Reset dialog.returnValue on close so Esc dismissals never leak stale button values
for (const dialog of document.querySelectorAll("dialog")) {
  dialog.addEventListener("close", () => {
    const val = dialog.returnValue;
    dialog.returnValue = "";
    if (dialog.id === "auth-dialog") {
      resetAuthTokenVisibility();
    }
    if (dialog.id === "remove-dialog" && val === "delete" && state.pendingRemoveName) {
      const target = state.pendingRemoveName;
      const targetMac = state.pendingRemoveMac;
      const shouldUnpair =
        state.pendingRemoveIsHomeKit && document.getElementById("remove-unpair-hk").checked;
      state.pendingRemoveName = "";
      state.pendingRemoveMac = "";
      state.pendingRemoveIsHomeKit = false;
      void hub.performRemoveDevice(target, shouldUnpair ? targetMac : "");
    }
  });
}

for (const closeBtn of document.querySelectorAll("[data-close-dialog]")) {
  closeBtn.addEventListener("click", () => {
    const dlg = document.getElementById(closeBtn.getAttribute("data-close-dialog"));
    if (dlg) dlg.close();
  });
}

// --- Deferred Validation ARIA Sync + Fallback ---
const linkError = (elNode, shown) => {
  const errorId = elNode.dataset ? elNode.dataset.error : "";
  if (!errorId) return;
  const ids = (elNode.getAttribute("aria-describedby") || "")
    .split(/\s+/)
    .filter((id) => id && id !== errorId);
  if (shown) ids.push(errorId);
  if (ids.length) elNode.setAttribute("aria-describedby", ids.join(" "));
  else elNode.removeAttribute("aria-describedby");
};

const announcer = document.createElement("div");
announcer.setAttribute("aria-live", "polite");
announcer.classList.add("visually-hidden");
document.body.append(announcer);
let announceTimer;
let announcedField;

const spokenText = (node) => {
  const copy = node.cloneNode(true);
  copy.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
  copy.querySelectorAll('[role="img"][aria-label]').forEach((n) => {
    n.replaceWith(`${n.getAttribute("aria-label")}: `);
  });
  return (copy.textContent || "").replace(/\s+/g, " ").trim();
};

const announceError = (elNode) => {
  const error = document.getElementById(elNode.dataset.error);
  if (!error) return;
  const label = elNode.labels && elNode.labels[0] ? `${spokenText(elNode.labels[0])}: ` : "";
  clearTimeout(announceTimer);
  announcer.textContent = "";
  announcedField = elNode;
  announceTimer = setTimeout(() => {
    announcer.textContent = label + spokenText(error);
  }, 500);
};

const supportsUserInvalid = CSS.supports("selector(:user-invalid)");
const flagged = new WeakSet();
const announced = new WeakSet();
const fallbackDirty = new WeakMap();

const syncAria = (elNode, announce = false) => {
  if (!elNode || !elNode.matches || !elNode.matches("input, select, textarea")) return;
  let invalid = false;
  if (supportsUserInvalid) {
    invalid = elNode.matches(":user-invalid");
  } else {
    const d = fallbackDirty.get(elNode);
    invalid = Boolean(d && d.hasInteracted && d.hasBlurred && !elNode.validity.valid);
    elNode.classList.toggle("user-invalid-fallback", invalid);
  }
  if (invalid) {
    if (announce && !announced.has(elNode)) {
      announceError(elNode);
      announced.add(elNode);
    }
    elNode.setAttribute("aria-invalid", "true");
    linkError(elNode, true);
    flagged.add(elNode);
  } else if (flagged.has(elNode) || elNode.getAttribute("aria-invalid") !== "true") {
    elNode.setAttribute("aria-invalid", "false");
    linkError(elNode, false);
    flagged.delete(elNode);
    announced.delete(elNode);
    if (announcedField === elNode) {
      clearTimeout(announceTimer);
      announcer.textContent = "";
    }
  }
};

document.querySelectorAll("input, select, textarea").forEach((n) => syncAria(n));

document.addEventListener("blur", (e) => {
  if (!supportsUserInvalid && e.target && e.target.checkValidity) {
    const st = fallbackDirty.get(e.target) || { hasInteracted: false, hasBlurred: false };
    st.hasBlurred = true;
    fallbackDirty.set(e.target, st);
  }
  syncAria(e.target, true);
}, true);

document.addEventListener("input", (e) => {
  if (!supportsUserInvalid && e.target && e.target.checkValidity) {
    const st = fallbackDirty.get(e.target) || { hasInteracted: false, hasBlurred: false };
    st.hasInteracted = true;
    fallbackDirty.set(e.target, st);
  }
  if (e.target && e.target.hasAttribute && e.target.hasAttribute("aria-invalid")) {
    syncAria(e.target);
  }
});

document.addEventListener("change", (e) => syncAria(e.target, true), true);

document.addEventListener("invalid", (e) => {
  if (!supportsUserInvalid && e.target) {
    fallbackDirty.set(e.target, { hasInteracted: true, hasBlurred: true });
  }
  announced.add(e.target);
  syncAria(e.target);
}, true);

document.addEventListener("reset", (e) => {
  setTimeout(() => {
    [...(e.target.elements || [])].forEach((n) => {
      fallbackDirty.delete(n);
      syncAria(n);
    });
  });
}, true);

// --- Helpers ---
const el = (tag, attrs = {}, children = []) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined) continue;
    if (k === "className") node.className = v;
    else if (k === "textContent") node.textContent = v;
    else node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
};

const plural = (count, singular, pluralWord = `${singular}s`) =>
  `${count} ${count === 1 ? singular : pluralWord}`;

const sentenceCase = (slugText) => {
  const words = String(slugText || "").replace(/[_-]+/g, " ").trim();
  if (!words) return "";
  return words.charAt(0).toUpperCase() + words.slice(1);
};

const normalizeHexString = (raw) =>
  String(raw || "")
    .trim()
    .replace(/^0x/i, "")
    .replace(/[:\-\s]+/g, "")
    .toLowerCase();

const suggestMatchPrefix = (advName) => {
  const trimmed = String(advName || "").trim();
  if (!trimmed) return "";
  const stripped = trimmed.replace(/([_\-\s]+[0-9A-Fa-f]{2,8})$/, "");
  return stripped.length >= 3 ? stripped : trimmed;
};

// Works on both HTTPS/localhost SecureContexts and plain LAN http://<IP>:8000 (including inside open modals)
const copyText = async (text) => {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to selection copy
    }
  }
  const host = document.querySelector("dialog[open]") || document.body;
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "-9999px";
  area.style.opacity = "0";
  host.append(area);
  area.focus();
  area.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  } finally {
    area.remove();
  }
  return copied;
};

const getToken = () => sessionStorage.getItem(TOKEN_STORAGE_KEY) || "";
const setToken = (val) => {
  if (val) sessionStorage.setItem(TOKEN_STORAGE_KEY, val);
  else sessionStorage.removeItem(TOKEN_STORAGE_KEY);
};

const formatApiError = (data, statusCode) => {
  if (!data) return `Request failed (${statusCode})`;
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail
      .map((item) => {
        const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "";
        const msg = item.msg || "Invalid value";
        return field && field !== "body" ? `${field}: ${msg}` : msg;
      })
      .join(" · ");
  }
  return `Request failed (${statusCode})`;
};

const showBanner = (message, kind = "info") => {
  const banner = document.getElementById("feedback-banner");
  const textNode = document.getElementById("feedback-text");
  banner.className = "feedback-banner";
  if (kind === "error") banner.classList.add("is-error");
  if (kind === "ok") banner.classList.add("is-ok");
  banner.setAttribute("role", kind === "error" ? "alert" : "status");
  banner.setAttribute("aria-live", kind === "error" ? "assertive" : "polite");
  textNode.textContent = message;
  banner.hidden = false;
};

const setDialogAlert = (alertId, message) => {
  const box = document.getElementById(alertId);
  if (!box) return;
  if (!message) {
    box.textContent = "";
    box.hidden = true;
  } else {
    box.textContent = message;
    box.hidden = false;
  }
};

document.getElementById("btn-dismiss-banner").addEventListener("click", () => {
  document.getElementById("feedback-banner").hidden = true;
});

const apiFetch = async (path, options = {}, { customToken = null, suppressAuthModal = false } = {}) => {
  const headers = new Headers(options.headers || {});
  const token = customToken !== null ? customToken : getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const resp = await fetch(path, { credentials: "same-origin", ...options, headers });
  if (resp.status === 401) {
    state.authenticated = false;
    if (!suppressAuthModal) {
      setDialogAlert("auth-dialog-alert", "");
      openModal("auth-dialog");
    }
    throw new Error("Enter your server API key to continue.");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(formatApiError(data, resp.status));
  }
  return data;
};

const slugify = (raw) => {
  const cleaned = String(raw || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!cleaned || cleaned === "raw") return "custom_ble_device";
  return /^[a-z0-9]/.test(cleaned) ? cleaned : `dev_${cleaned}`;
};

const hexToRgb = (hexColor) => {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hexColor || "");
  if (!m) return { r: 255, g: 255, b: 255 };
  return { r: parseInt(m[1], 16), g: parseInt(m[2], 16), b: parseInt(m[3], 16) };
};

const buildSignalMeter = (rssi, sigTier) => {
  if (rssi === null || rssi === undefined) return null;
  const tier = sigTier || (rssi >= -65 ? "strong" : rssi >= -80 ? "fair" : "weak");
  const labelMap = {
    strong: `Strong (${rssi} dBm)`,
    fair: `Fair (${rssi} dBm)`,
    weak: `Weak (${rssi} dBm — move USB adapter closer)`,
  };
  const bars = el("span", { className: `sig-meter ${tier}`, "aria-hidden": "true" }, [
    el("span"),
    el("span"),
    el("span"),
    el("span"),
  ]);
  return el("span", { className: "tabular", style: "display:inline-flex;align-items:center;gap:0.375rem;" }, [
    bars,
    el("span", { textContent: labelMap[tier] || `${rssi} dBm` }),
  ]);
};

export const sampleParamsForCommand = (cmdDesc) => {
  if (!cmdDesc || !cmdDesc.params) return null;
  const keys = Object.keys(cmdDesc.params);
  if (keys.length === 0) return null;
  const out = {};
  for (const [k, spec] of Object.entries(cmdDesc.params)) {
    if (spec.default !== null && spec.default !== undefined) out[k] = spec.default;
    else if (spec.choices && spec.choices.length) out[k] = spec.choices[0];
    else if (spec.type === "int" || spec.type === "float") out[k] = spec.min !== null ? spec.min : 50;
    else if (spec.type === "bool") out[k] = true;
    else out[k] = "01";
  }
  return out;
};

export const formatReadingsParts = (r = {}) => {
  const parts = [];
  if (r.temperature_c !== undefined && r.temperature_c !== null) parts.push(`${r.temperature_c} °C`);
  if (r.humidity_pct !== undefined && r.humidity_pct !== null) parts.push(`${r.humidity_pct}% RH`);
  if (r.pressure_hpa !== undefined && r.pressure_hpa !== null) parts.push(`${r.pressure_hpa} hPa`);
  if (r.co2_ppm !== undefined && r.co2_ppm !== null) parts.push(`${r.co2_ppm} ppm CO₂`);
  if (r.illuminance_lux !== undefined && r.illuminance_lux !== null) parts.push(`${r.illuminance_lux} lx`);
  if (r.moisture_pct !== undefined && r.moisture_pct !== null) parts.push(`${r.moisture_pct}% moisture`);
  if (r.door_open !== undefined && r.door_open !== null) parts.push(r.door_open ? "Open" : "Closed");
  if (r.window_open !== undefined && r.window_open !== null) parts.push(r.window_open ? "Window open" : "Window closed");
  if (r.motion === true) parts.push("Motion");
  if (r.button_event) parts.push(`Button: ${String(r.button_event).replace(/_/g, " ")}`);
  if (r.voltage_v !== undefined && r.voltage_v !== null) parts.push(`${r.voltage_v} V`);
  if (r.battery_pct !== undefined && r.battery_pct !== null) parts.push(`${r.battery_pct}% battery`);
  return parts;
};

export {
  TOKEN_STORAGE_KEY,
  state,
  resetAuthTokenVisibility,
  openModal,
  syncAria,
  el,
  plural,
  sentenceCase,
  normalizeHexString,
  suggestMatchPrefix,
  copyText,
  getToken,
  setToken,
  formatApiError,
  showBanner,
  setDialogAlert,
  apiFetch,
  slugify,
  hexToRgb,
  buildSignalMeter,
};
