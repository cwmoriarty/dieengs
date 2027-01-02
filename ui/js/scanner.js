import {
  apiFetch,
  buildSignalMeter,
  el,
  formatReadingsParts,
  hub,
  openModal,
  plural,
  setDialogAlert,
  showBanner,
  slugify,
  state,
} from "./core.js";

// --- Scan and Auto-Fingerprinting UI ---
const makeScannedCard = (item) => {
  const fp = item.fingerprint;
  let tagClass = "tag";
  let tagLabel = "Unidentified";
  if (fp.support === "ready") {
    tagClass = "tag ready";
    tagLabel = "Ready";
  } else if (fp.support === "customizable") {
    tagClass = "tag";
    tagLabel = "Customizable GATT";
  } else if (fp.support === "encrypted") {
    tagClass = "tag warn";
    tagLabel = "Encrypted lock/key";
  } else if (fp.support === "passive") {
    tagClass = "tag";
    tagLabel = "Broadcast sensor";
  } else if (fp.support === "personal") {
    tagClass = "tag";
    tagLabel = "Personal device";
  }

  const titleText =
    fp.brand && fp.brand !== "Unknown" && fp.brand !== "Unnamed Beacon"
      ? fp.product
      : item.name || fp.product;

  const cardNote = el("p", { className: "card-live-note", role: "status", "aria-live": "polite", hidden: "" });
  const actionRow = el("div", { className: "card-footer" });
  const leftActions = el("div", { className: "footer-btn-group" });

  if (fp.already_registered) {
    leftActions.append(
      el("span", {
        className: "tag ready",
        textContent: `Saved as ${fp.already_registered}`,
      })
    );
  } else if (
    fp.support === "ready" &&
    (fp.suggested_driver === "homekit_ble_lock" || fp.suggested_driver === "homekit_ble_accessory")
  ) {
    const pairBtn = el("button", {
      type: "button",
      className: "primary compact",
      textContent: "Pair with HomeKit code",
      "aria-label": `Pair ${titleText} with HomeKit code`,
    });
    pairBtn.addEventListener("click", () => openHomeKitPairDialog(item));
    leftActions.append(pairBtn);
  } else if (fp.support === "passive" && fp.monitorable) {
    const monitorBtn = el("button", {
      type: "button",
      className: "primary compact",
      textContent: "Monitor sensor",
      "aria-label": `Monitor ${titleText}`,
    });
    monitorBtn.addEventListener("click", () => {
      openSetupDialog({
        ...item,
        fingerprint: {
          ...fp,
          suggested_driver: fp.suggested_monitor_driver || "passive_ble_sensor",
        },
      });
    });
    leftActions.append(monitorBtn);
  } else if (fp.support === "ready" && fp.suggested_driver) {
    const setupBtn = el("button", {
      type: "button",
      className: "primary compact",
      textContent: "Set up",
      "aria-label": `Set up ${titleText}`,
    });
    setupBtn.addEventListener("click", () => openSetupDialog(item));

    const testBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: "Test",
      "aria-label": `Test ${titleText}`,
    });
    testBtn.addEventListener("click", async () => {
      testBtn.disabled = true;
      try {
        const res = await apiFetch("/test", {
          method: "POST",
          body: JSON.stringify({ mac: item.mac, driver: fp.suggested_driver }),
        });
        cardNote.textContent = `Ran '${res.command}' in ${Math.round(res.duration_ms)} ms`;
        cardNote.className = "card-live-note";
        cardNote.hidden = false;
      } catch (err) {
        cardNote.textContent = err.message;
        cardNote.className = "card-live-note is-err";
        cardNote.hidden = false;
      } finally {
        testBtn.disabled = false;
      }
    });
    leftActions.append(setupBtn, testBtn);
  } else if (fp.support === "customizable" || fp.support === "unknown") {
    const buildBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: "Inspect and build profile",
      "aria-label": `Inspect and build profile for ${titleText}`,
    });
    buildBtn.addEventListener("click", () => hub.openStudioDialog(item));
    leftActions.append(buildBtn);
  }

  actionRow.append(leftActions);

  // Offer secondary GATT inspect link on ready devices without cluttering passive/personal beacons
  if (fp.support === "ready") {
    const inspectBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: "Inspect GATT",
      "aria-label": `Inspect GATT for ${titleText}`,
    });
    inspectBtn.addEventListener("click", () => hub.openStudioDialog(item));
    actionRow.append(inspectBtn);
  }

  const readingParts = formatReadingsParts(item.readings || {});
  const readingEl =
    readingParts.length > 0
      ? el("p", { className: "meta-row tabular" }, [
          el("span", { className: "tag ready", textContent: readingParts.join(" · ") }),
        ])
      : null;

  return el("li", { className: "card" }, [
    el("div", { className: "card-top" }, [
      el("div", {}, [
        el("h3", { textContent: titleText }),
        el("p", { className: "meta-row" }, [
          el("code", { textContent: item.mac }),
          item.name ? el("span", { textContent: item.name }) : null,
          buildSignalMeter(item.rssi, fp.signal),
        ]),
      ]),
      el("span", { className: tagClass, textContent: tagLabel }),
    ]),
    readingEl,
    el("p", { className: "section-sub", textContent: fp.note || "" }),
    cardNote,
    actionRow.childElementCount > 0 ? actionRow : null,
  ]);
};

const renderScanResults = () => {
  const wrap = document.getElementById("scan-results");
  const filterWrap = document.getElementById("scan-filter-wrap");
  wrap.replaceChildren();

  if (state.scannedDevices.length === 0) {
    filterWrap.hidden = true;
    return;
  }
  filterWrap.hidden = false;

  const q = state.filterQuery.trim().toLowerCase();
  const filtered = state.scannedDevices.filter((d) => {
    if (!q) return true;
    const hay = [
      d.mac,
      d.name || "",
      d.fingerprint.brand || "",
      d.fingerprint.product || "",
      d.fingerprint.note || "",
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  });

  const foreground = filtered.filter((d) => !d.fingerprint.is_background);
  const background = filtered.filter((d) => d.fingerprint.is_background);

  if (foreground.length > 0) {
    const fgGrid = el("ul", { className: "card-grid" });
    for (const item of foreground) fgGrid.append(makeScannedCard(item));
    wrap.append(fgGrid);
  } else {
    wrap.append(
      el("div", { className: "empty-box" }, [
        el("p", {
          textContent: q
            ? "No devices matched your filter."
            : "No smart-home actuators advertised during this scan. Wake your device or expand background signals below.",
        }),
      ])
    );
  }

  if (background.length > 0) {
    const bgGrid = el("ul", { className: "card-grid" });
    for (const item of background) bgGrid.append(makeScannedCard(item));
    const disclosure = el("details", { className: "bg-disclosure" }, [
      el("summary", {
        textContent: `Background phones, computers, and unnamed beacons (${background.length})`,
      }),
      bgGrid,
    ]);
    wrap.append(disclosure);
  }
};

const runScan = async () => {
  const btn = document.getElementById("btn-scan");
  const summary = document.getElementById("scan-summary");
  btn.disabled = true;
  btn.textContent = "Scanning…";
  summary.textContent = "Listening for Bluetooth LE advertisements (5 seconds)…";
  try {
    const res = await apiFetch("/scan?timeout=5");
    state.scannedDevices = res.devices || [];
    const readyCount = state.scannedDevices.filter((d) => d.fingerprint.support === "ready").length;
    summary.textContent = `Found ${plural(res.count, "Bluetooth signal")} in ${Math.round(res.duration_ms)} ms (${readyCount} ready for instant setup).`;
    renderScanResults();
  } catch (err) {
    summary.textContent = "Scan did not complete.";
    showBanner(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Scan nearby";
  }
};

// --- Setup and Edit Device Dialog ---
const populateDriverSelect = (selectedId) => {
  const sel = document.getElementById("setup-driver");
  sel.replaceChildren();
  for (const drv of state.drivers) {
    const opt = el("option", {
      value: drv.id,
      textContent: `${drv.name} (${drv.id})`,
    });
    if (drv.id === selectedId) opt.selected = true;
    sel.append(opt);
  }
};

const openSetupDialog = (item) => {
  state.setupEditMode = false;
  state.editingEntry = null;
  setDialogAlert("setup-dialog-alert", "");
  document.getElementById("setup-form").reset();
  const fp = item.fingerprint;
  document.getElementById("setup-dialog-title").textContent = "Set up device";
  document.getElementById("setup-submit-btn").textContent = "Save device";
  populateDriverSelect(fp.suggested_driver || (state.drivers[0] && state.drivers[0].id));
  document.getElementById("setup-detected-summary").textContent =
    `Detected ${fp.product} (${item.mac}). Test it or choose a room label to save.`;
  const nameInput = document.getElementById("setup-name");
  nameInput.readOnly = false;
  nameInput.value = fp.suggested_name || slugify(fp.product);
  document.getElementById("setup-mac").value = item.mac;
  document.getElementById("setup-desc").value = fp.product || "";
  openModal("setup-dialog");
};

const loadHomeKitPairingsInDialog = async () => {
  const wrap = document.getElementById("hk-pairings-wrap");
  const list = document.getElementById("hk-pairings-list");
  list.replaceChildren();
  try {
    const data = await apiFetch("/homekit/pairings", {}, { suppressAuthModal: true });
    const pairings = data.pairings || [];
    if (pairings.length === 0) {
      wrap.hidden = true;
      return;
    }
    wrap.hidden = false;
    for (const p of pairings) {
      const displayName = p.name || p.alias;
      const label = displayName ? `${displayName} (${p.mac})` : p.mac;
      const unpairBtn = el("button", {
        type: "button",
        className: "compact danger",
        textContent: "Unpair",
        "aria-label": `Unpair ${label}`,
      });
      unpairBtn.addEventListener("click", async () => {
        setDialogAlert("hk-dialog-alert", "");
        unpairBtn.disabled = true;
        try {
          const res = await apiFetch(`/homekit/pairings/${encodeURIComponent(p.mac)}`, { method: "DELETE" });
          await loadHomeKitPairingsInDialog();
          showBanner(
            res && res.remote_unpaired === false
              ? `Deleted local HomeKit key for ${p.mac} (accessory was unreachable over BLE).`
              : `Unpaired HomeKit accessory ${p.mac}.`,
            "ok"
          );
        } catch (err) {
          setDialogAlert("hk-dialog-alert", err.message);
          unpairBtn.disabled = false;
        }
      });
      list.append(
        el("li", { className: "custom-drv-item" }, [
          el("span", { textContent: label }),
          unpairBtn,
        ])
      );
    }
  } catch {
    wrap.hidden = true;
  }
};

let hkPairDriver = "homekit_ble_lock";

const openHomeKitPairDialog = (item) => {
  setDialogAlert("hk-dialog-alert", "");
  document.getElementById("homekit-pair-form").reset();
  const fp = (item && item.fingerprint) || {};
  const mac = (item && item.mac) || "";
  hkPairDriver =
    fp.suggested_driver === "homekit_ble_accessory" ? "homekit_ble_accessory" : "homekit_ble_lock";
  const drvSelect = document.getElementById("hk-driver");
  if (drvSelect) drvSelect.value = hkPairDriver;
  document.getElementById("hk-detected-summary").textContent = mac
    ? `Pair ${fp.product || "HomeKit BLE accessory"} (${mac}) locally using its 8-digit HomeKit setup code.`
    : "Pair a HomeKit BLE lock, light, plug, blind, thermostat, or sensor locally using its MAC address and 8-digit HomeKit code.";
  document.getElementById("hk-code").value = "";
  document.getElementById("hk-desc").value = fp.product || "HomeKit accessory";
  document.getElementById("hk-name").value = fp.suggested_name || slugify(fp.product || "homekit_device");
  document.getElementById("hk-mac").value = mac;
  void loadHomeKitPairingsInDialog();
  openModal("homekit-pair-dialog");
};

document.getElementById("btn-open-hk-pair").addEventListener("click", () => openHomeKitPairDialog(null));

document.getElementById("homekit-pair-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  if (!form.reportValidity()) return;
  const btn = document.getElementById("hk-submit-btn");
  btn.disabled = true;
  btn.textContent = "Pairing…";
  setDialogAlert("hk-dialog-alert", "");
  try {
    const drvSelect = document.getElementById("hk-driver");
    const payload = {
      mac: document.getElementById("hk-mac").value.trim(),
      setup_code: document.getElementById("hk-code").value.trim(),
      name: document.getElementById("hk-name").value.trim(),
      description: document.getElementById("hk-desc").value.trim(),
      driver: (drvSelect && drvSelect.value) || hkPairDriver,
    };
    const res = await apiFetch("/homekit/pair", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    document.getElementById("homekit-pair-dialog").close();
    await hub.refreshDevicesAndDrivers();
    const savedName = (res.saved && res.saved.name) || payload.name;
    const savedMac = ((res.saved && res.saved.device && res.saved.device.mac) || payload.mac).toUpperCase();
    for (const dev of state.scannedDevices) {
      if (dev.mac.toUpperCase() === savedMac) {
        dev.fingerprint.already_registered = savedName;
      }
    }
    renderScanResults();
    showBanner(`Paired and saved '${savedName}' via local HomeKit BLE.`, "ok");
  } catch (err) {
    setDialogAlert("hk-dialog-alert", err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Pair and save";
  }
});

const openEditDeviceDialog = (name, entry) => {
  state.setupEditMode = true;
  state.editingEntry = entry;
  setDialogAlert("setup-dialog-alert", "");
  document.getElementById("setup-form").reset();
  document.getElementById("setup-dialog-title").textContent = `Edit ${name}`;
  document.getElementById("setup-submit-btn").textContent = "Save changes";
  populateDriverSelect(entry.driver);
  document.getElementById("setup-detected-summary").textContent =
    "Update room label, Bluetooth address, or driver profile.";
  const nameInput = document.getElementById("setup-name");
  nameInput.value = name;
  nameInput.readOnly = true;
  document.getElementById("setup-mac").value = entry.mac;
  document.getElementById("setup-desc").value = entry.description || "";
  openModal("setup-dialog");
};

document.getElementById("btn-setup-test").addEventListener("click", async () => {
  setDialogAlert("setup-dialog-alert", "");
  const mac = document.getElementById("setup-mac").value.trim();
  const driver = document.getElementById("setup-driver").value;
  if (!mac || !driver) {
    setDialogAlert("setup-dialog-alert", "Enter a Bluetooth address and driver profile first.");
    return;
  }
  const btn = document.getElementById("btn-setup-test");
  btn.disabled = true;
  btn.textContent = "Testing…";
  try {
    const res = await apiFetch("/test", {
      method: "POST",
      body: JSON.stringify({ mac, driver }),
    });
    btn.textContent = `Sent '${res.command}' (${Math.round(res.duration_ms)} ms)`;
    setTimeout(() => {
      btn.textContent = "Test device";
    }, 1800);
  } catch (err) {
    setDialogAlert("setup-dialog-alert", err.message);
    btn.textContent = "Test device";
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("setup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setDialogAlert("setup-dialog-alert", "");
  const form = e.currentTarget;
  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }
  const submitBtn = document.getElementById("setup-submit-btn");
  submitBtn.disabled = true;
  try {
    const prevEntry = state.setupEditMode ? state.editingEntry : null;
    const payload = {
      name: document.getElementById("setup-name").value.trim(),
      driver: document.getElementById("setup-driver").value,
      mac: document.getElementById("setup-mac").value.trim(),
      description: document.getElementById("setup-desc").value.trim(),
      overwrite: state.setupEditMode,
    };
    if (prevEntry) {
      if (prevEntry.adapter !== undefined && prevEntry.adapter !== null) payload.adapter = prevEntry.adapter;
      if (prevEntry.connect_timeout !== undefined && prevEntry.connect_timeout !== null) {
        payload.connect_timeout = prevEntry.connect_timeout;
      }
      if (prevEntry.retries !== undefined && prevEntry.retries !== null) payload.retries = prevEntry.retries;
      if (prevEntry.default_params !== undefined && prevEntry.default_params !== null) {
        payload.default_params = prevEntry.default_params;
      }
    }
    const saved = await apiFetch("/devices", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    document.getElementById("setup-dialog").close();
    showBanner(
      state.setupEditMode ? `Updated ${saved.name}` : `Saved ${saved.name} — ready under My devices`,
      "ok"
    );
    await hub.refreshDevicesAndDrivers();
    const newMacUpper = saved.device.mac.toUpperCase();
    for (const dev of state.scannedDevices) {
      if (dev.fingerprint.already_registered === saved.name && dev.mac.toUpperCase() !== newMacUpper) {
        dev.fingerprint.already_registered = null;
      }
      if (dev.mac.toUpperCase() === newMacUpper) {
        dev.fingerprint.already_registered = saved.name;
      }
    }
    renderScanResults();
  } catch (err) {
    setDialogAlert("setup-dialog-alert", err.message);
  } finally {
    submitBtn.disabled = false;
  }
});

export {
  renderScanResults,
  runScan,
  openSetupDialog,
  openEditDeviceDialog,
  openHomeKitPairDialog,
};
