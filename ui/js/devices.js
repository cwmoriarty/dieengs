import {
  apiFetch,
  copyText,
  el,
  formatReadingsParts,
  getToken,
  hexToRgb,
  hub,
  openModal,
  plural,
  sentenceCase,
  setDialogAlert,
  showBanner,
  state,
} from "./core.js";

// --- Render Header, RF Telemetry Strip, and Health ---
const renderTelemetryStrip = () => {
  const radioEl = document.getElementById("tele-radio");
  const poolEl = document.getElementById("tele-pool");
  const latEl = document.getElementById("tele-latency");
  const invEl = document.getElementById("tele-inventory");
  const diagBtn = document.getElementById("btn-open-diag");
  const verEl = document.getElementById("model-version");
  if (!state.health) {
    radioEl.textContent = "Offline";
    radioEl.className = "telemetry-val is-warn";
    return;
  }
  const h = state.health;
  if (verEl && h.version) verEl.textContent = `BLE-${h.version}`;
  const ready = Boolean(h.dbus_ready && h.adapter_present !== false);
  const warns = Array.isArray(h.warnings) ? h.warnings : [];
  const radioText = h.scanning
    ? "Scanning"
    : h.demo_mode
      ? "Demo radio"
      : ready
        ? (h.backend === "bumble" ? "Bumble USB" : "Ready")
        : "Check USB";
  radioEl.replaceChildren(
    el("span", { className: ready && warns.length === 0 ? "status-dot ok" : "status-dot warn", "aria-hidden": "true" }),
    el("span", { textContent: radioText })
  );
  radioEl.className = ready && warns.length === 0 ? "telemetry-val is-accent" : "telemetry-val is-warn";
  if (diagBtn) {
    diagBtn.textContent = warns.length > 0 ? `Diagnostics (${warns.length})` : "Diagnostics";
  }

  const stats = h.ble_stats || {};
  const active = stats.active_warm_links || 0;
  const maxLinks = stats.max_warm_connections || 4;
  poolEl.textContent = `${active} / ${maxLinks} warm`;
  poolEl.className = active > 0 ? "telemetry-val is-accent" : "telemetry-val";

  if (stats.warm_avg_ms !== null && stats.warm_avg_ms !== undefined) {
    const speed = stats.speedup_ratio && stats.speedup_ratio >= 2 ? ` · ${stats.speedup_ratio}x` : "";
    latEl.textContent = `${Math.round(stats.warm_avg_ms)} ms${speed}`;
    latEl.className = "telemetry-val is-accent";
  } else if (stats.cold_avg_ms !== null && stats.cold_avg_ms !== undefined) {
    latEl.textContent = `${Math.round(stats.cold_avg_ms)} ms cold`;
    latEl.className = "telemetry-val";
  } else {
    latEl.textContent = "Standby";
    latEl.className = "telemetry-val";
  }

  const devCount = Object.keys(state.devices).length || h.devices_loaded || 0;
  const drvCount = state.drivers.length || h.drivers_loaded || 0;
  invEl.textContent = `${devCount} dev · ${drvCount} drv`;
};

const renderHealth = () => {
  const statusEl = document.getElementById("bridge-status");
  const footCounts = document.getElementById("footer-counts");
  const authBtn = document.getElementById("btn-open-auth");
  statusEl.replaceChildren();

  if (!state.health) {
    statusEl.append(
      el("span", { className: "status-dot warn", "aria-hidden": "true" }),
      el("span", { textContent: "Bridge unreachable" })
    );
    renderTelemetryStrip();
    return;
  }
  const h = state.health;
  const adapterReady = Boolean(h.dbus_ready && h.adapter_present !== false);
  let statusLabel = "Bluetooth ready";
  if (!h.dbus_ready) statusLabel = "D-Bus socket unavailable";
  else if (h.adapter_present === false) statusLabel = "No USB Bluetooth adapter detected";
  else if (h.ng_ubt_loaded) statusLabel = "FreeBSD ng_ubt conflict";

  statusEl.append(
    el("span", { className: adapterReady && !h.ng_ubt_loaded ? "status-dot ok" : "status-dot warn", "aria-hidden": "true" }),
    el("span", { textContent: statusLabel })
  );

  if (h.mqtt_enabled) {
    statusEl.append(
      el("span", {
        className: h.mqtt_connected ? "tag ready" : "tag warn",
        textContent: h.mqtt_connected ? "MQTT online" : "MQTT reconnecting",
      })
    );
  }

  if (h.auth_required) {
    authBtn.hidden = false;
    authBtn.textContent = state.authenticated || getToken() ? "Account" : "Sign in";
  } else {
    authBtn.hidden = true;
  }

  footCounts.textContent = `${plural(state.drivers.length, "driver")} · ${h.catalog_signatures || 54} BLE signatures · Local LAN only`;
  renderTelemetryStrip();
};

// --- Render Configured Devices ---
const buildCommandControls = (deviceName, driverMeta, cardNoteEl) => {
  const wrap = el("div", { className: "cmd-stack" });
  if (!driverMeta || !driverMeta.commands) return wrap;

  const showCardResult = (text, isErr = false) => {
    cardNoteEl.textContent = text;
    cardNoteEl.className = isErr ? "card-live-note is-err" : "card-live-note";
    cardNoteEl.hidden = false;
  };

  const staticRow = el("div", { className: "cmd-buttons" });
  const paramForms = [];

  for (const [cmdName, cmdDesc] of Object.entries(driverMeta.commands)) {
    const params = cmdDesc.params || {};
    const paramKeys = Object.keys(params);

    if (paramKeys.length === 0) {
      const btn = el("button", {
        type: "button",
        textContent: sentenceCase(cmdName),
      });
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          const res = await apiFetch(`/devices/${encodeURIComponent(deviceName)}/${encodeURIComponent(cmdName)}`, {
            method: "POST",
          });
          const mode = res.warm_hit ? "warm" : "cold";
          showCardResult(`${sentenceCase(cmdName)} · ${Math.round(res.duration_ms)} ms (${mode})`);
        } catch (err) {
          showCardResult(err.message, true);
        } finally {
          btn.disabled = false;
        }
      });
      staticRow.append(btn);
      continue;
    }

    if (
      paramKeys.includes("r") &&
      paramKeys.includes("g") &&
      paramKeys.includes("b") &&
      paramKeys.every((k) => k === "r" || k === "g" || k === "b" || params[k].required === false)
    ) {
      const colorId = `color-${deviceName}-${cmdName}`;
      const colorInput = el("input", {
        type: "color",
        id: colorId,
        name: "rgb",
        value: "#4da3ff",
      });
      const submitBtn = el("button", {
        type: "submit",
        className: "compact",
        textContent: `Set ${cmdName.replace(/_/g, " ")}`,
      });
      const form = el(
        "form",
        { className: "param-form", action: `/devices/${deviceName}/${cmdName}`, method: "POST" },
        [
          el("label", { for: colorId, textContent: `${sentenceCase(cmdName)} (RGB)` }),
          el("div", { className: "param-inline" }, [colorInput, submitBtn]),
        ]
      );
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        submitBtn.disabled = true;
        try {
          const rgb = hexToRgb(colorInput.value);
          const res = await apiFetch(`/devices/${encodeURIComponent(deviceName)}/${encodeURIComponent(cmdName)}`, {
            method: "POST",
            body: JSON.stringify(rgb),
          });
          const mode = res.warm_hit ? "warm" : "cold";
          showCardResult(`${sentenceCase(cmdName)} · ${Math.round(res.duration_ms)} ms (${mode})`);
        } catch (err) {
          showCardResult(err.message, true);
        } finally {
          submitBtn.disabled = false;
        }
      });
      paramForms.push(form);
      continue;
    }

    if (
      paramKeys.length === 1 &&
      (params[paramKeys[0]].type === "int" || params[paramKeys[0]].type === "float") &&
      params[paramKeys[0]].min !== null &&
      params[paramKeys[0]].max !== null
    ) {
      const pKey = paramKeys[0];
      const pSpec = params[pKey];
      const rangeId = `range-${deviceName}-${cmdName}-${pKey}`;
      const initVal = pSpec.default !== null && pSpec.default !== undefined ? pSpec.default : Math.round((pSpec.min + pSpec.max) / 2);
      const outputEl = el("output", { for: rangeId, textContent: String(initVal) });
      const rangeInput = el("input", {
        type: "range",
        id: rangeId,
        name: pKey,
        min: pSpec.min,
        max: pSpec.max,
        step: pSpec.type === "float" ? "0.5" : "1",
        value: initVal,
      });
      rangeInput.addEventListener("input", () => {
        outputEl.textContent = rangeInput.value;
      });
      const submitBtn = el("button", { type: "submit", className: "compact", textContent: "Apply" });
      const midVal = pSpec.min === 1 && pSpec.max === 100 ? 50 : Math.round((pSpec.min + pSpec.max) / 2);
      const sliderCol = el("div", { className: "slider-track-col" }, [
        rangeInput,
        el("div", { className: "slider-scale", "aria-hidden": "true" }, [
          el("span", { textContent: String(pSpec.min) }),
          el("span", { textContent: String(midVal) }),
          el("span", { textContent: String(pSpec.max) }),
        ]),
      ]);
      const form = el(
        "form",
        { className: "param-form", action: `/devices/${deviceName}/${cmdName}`, method: "POST" },
        [
          el("label", { for: rangeId, textContent: `${sentenceCase(cmdName)} (${pSpec.min}–${pSpec.max})` }),
          el("div", { className: "param-inline" }, [sliderCol, outputEl, submitBtn]),
        ]
      );
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        submitBtn.disabled = true;
        try {
          const val = pSpec.type === "float" ? parseFloat(rangeInput.value) : parseInt(rangeInput.value, 10);
          const res = await apiFetch(`/devices/${encodeURIComponent(deviceName)}/${encodeURIComponent(cmdName)}`, {
            method: "POST",
            body: JSON.stringify({ [pKey]: val }),
          });
          const mode = res.warm_hit ? "warm" : "cold";
          showCardResult(`${sentenceCase(cmdName)} ${val} · ${Math.round(res.duration_ms)} ms (${mode})`);
        } catch (err) {
          showCardResult(err.message, true);
        } finally {
          submitBtn.disabled = false;
        }
      });
      paramForms.push(form);
      continue;
    }

    const genericForm = el("form", {
      className: "param-form",
      action: `/devices/${deviceName}/${cmdName}`,
      method: "POST",
    });
    const inputs = {};
    for (const [pKey, pSpec] of Object.entries(params)) {
      const fId = `param-${deviceName}-${cmdName}-${pKey}`;
      if (pSpec.choices && pSpec.choices.length) {
        const sel = el("select", { id: fId, name: pKey });
        for (const ch of pSpec.choices) {
          const opt = el("option", { value: ch, textContent: ch });
          if (pSpec.default !== null && pSpec.default !== undefined && String(ch) === String(pSpec.default)) {
            opt.selected = true;
          }
          sel.append(opt);
        }
        inputs[pKey] = () => sel.value;
        genericForm.append(el("label", { for: fId, textContent: `${sentenceCase(cmdName)}: ${pKey}` }), sel);
      } else {
        const inp = el("input", {
          type: "text",
          id: fId,
          name: pKey,
          value: pSpec.default !== null && pSpec.default !== undefined ? String(pSpec.default) : "",
          autocorrect: "off",
          autocapitalize: "none",
          spellcheck: "false",
        });
        inputs[pKey] = () => {
          const rawVal = inp.value.trim();
          if (pSpec.type === "int") return rawVal === "" ? undefined : parseInt(rawVal, 10);
          if (pSpec.type === "float") return rawVal === "" ? undefined : parseFloat(rawVal);
          if (pSpec.type === "bool") return ["1", "true", "yes", "on"].includes(rawVal.toLowerCase());
          return rawVal;
        };
        genericForm.append(el("label", { for: fId, textContent: `${sentenceCase(cmdName)}: ${pKey}` }), inp);
      }
    }
    const runBtn = el("button", { type: "submit", className: "compact", textContent: `Run ${cmdName}` });
    genericForm.append(runBtn);
    genericForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      runBtn.disabled = true;
      try {
        const bodyObj = {};
        for (const [k, getter] of Object.entries(inputs)) bodyObj[k] = getter();
        const res = await apiFetch(`/devices/${encodeURIComponent(deviceName)}/${encodeURIComponent(cmdName)}`, {
          method: "POST",
          body: JSON.stringify(bodyObj),
        });
        const mode = res.warm_hit ? "warm" : "cold";
        showCardResult(`${sentenceCase(cmdName)} · ${Math.round(res.duration_ms)} ms (${mode})`);
      } catch (err) {
        showCardResult(err.message, true);
      } finally {
        runBtn.disabled = false;
      }
    });
    paramForms.push(genericForm);
  }

  if (staticRow.childElementCount > 0) wrap.append(staticRow);
  for (const pf of paramForms) wrap.append(pf);
  return wrap;
};

const renderDevices = () => {
  const section = document.getElementById("devices-section");
  const container = document.getElementById("devices-container");
  container.replaceChildren();
  const entries = Object.entries(state.devices);

  if (entries.length === 0) {
    if (section) section.hidden = true;
    return;
  }
  if (section) section.hidden = false;

  const warmMacs = new Set((state.health && state.health.ble_stats && state.health.ble_stats.warm_macs) || []);
  const grid = el("ul", { className: "card-grid" });
  for (const [name, entry] of entries) {
    const driverMeta = state.driverMap.get(entry.driver);
    const headingText = entry.description ? entry.description : sentenceCase(name);
    const cardNoteEl = el("p", { className: "card-live-note", role: "status", "aria-live": "polite", hidden: "" });

    const apiBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: "Shortcuts and API",
      "aria-label": `Shortcuts and API for ${headingText}`,
    });
    apiBtn.addEventListener("click", () => openIntegrationDialog(name, entry, driverMeta));

    const isStatusDriver =
      entry.driver === "homekit_ble_lock" ||
      entry.driver === "homekit_ble_accessory" ||
      entry.driver === "passive_ble_sensor" ||
      entry.driver === "bluetooth_sig_gatt";
    const battBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: isStatusDriver ? "Status" : "Battery",
      "aria-label": `${isStatusDriver ? "Check status" : "Check battery"} for ${headingText}`,
    });
    battBtn.addEventListener("click", async () => {
      battBtn.disabled = true;
      try {
        if (isStatusDriver) {
          const res = await apiFetch(`/devices/${encodeURIComponent(name)}/status`);
          const readingParts = formatReadingsParts(res.readings || {});
          if (readingParts.length > 0) {
            const capPart =
              Array.isArray(res.capabilities) && res.capabilities.length > 0
                ? ` · [${res.capabilities.join(", ")}]`
                : "";
            const timePart = res.duration_ms ? ` (${Math.round(res.duration_ms)} ms)` : "";
            cardNoteEl.textContent = `${readingParts.join(" · ")}${capPart}${timePart}`;
          } else {
            const stateLabel = res.state
              ? res.state.charAt(0).toUpperCase() + res.state.slice(1)
              : "Ready";
            const battPart =
              res.battery_pct !== null && res.battery_pct !== undefined
                ? ` · Battery ${res.battery_pct}%`
                : "";
            const timePart = res.duration_ms ? ` (${Math.round(res.duration_ms)} ms)` : "";
            cardNoteEl.textContent = `${stateLabel}${battPart}${timePart}`;
          }
        } else {
          const res = await apiFetch(`/devices/${encodeURIComponent(name)}/battery`);
          cardNoteEl.textContent =
            res.battery_pct !== null && res.battery_pct !== undefined
              ? `Battery ${res.battery_pct}% (${Math.round(res.duration_ms)} ms)`
              : "Battery service not reported by this device";
        }
        cardNoteEl.className = "card-live-note";
        cardNoteEl.hidden = false;
      } catch (err) {
        cardNoteEl.textContent = err.message;
        cardNoteEl.className = "card-live-note is-err";
        cardNoteEl.hidden = false;
      } finally {
        battBtn.disabled = false;
      }
    });

    const editBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: "Edit",
      "aria-label": `Edit ${headingText}`,
    });
    editBtn.addEventListener("click", () => hub.openEditDeviceDialog(name, entry));

    const delBtn = el("button", {
      type: "button",
      className: "compact danger",
      textContent: "Remove",
      "aria-label": `Remove ${headingText}`,
    });
    delBtn.addEventListener("click", () => {
      state.pendingRemoveName = name;
      state.pendingRemoveMac = entry.mac;
      state.pendingRemoveIsHomeKit =
        entry.driver === "homekit_ble_lock" || entry.driver === "homekit_ble_accessory";
      const unpairWrap = document.getElementById("remove-unpair-wrap");
      unpairWrap.hidden = !state.pendingRemoveIsHomeKit;
      document.getElementById("remove-unpair-hk").checked = true;
      document.getElementById("remove-dialog-desc").textContent =
        `Remove ${headingText} (${name}, ${entry.mac})?`;
      openModal("remove-dialog");
    });

    const scannedMatch = state.scannedDevices.find(
      (d) => d.mac && d.mac.toUpperCase() === entry.mac.toUpperCase()
    );
    const liveParts = scannedMatch ? formatReadingsParts(scannedMatch.readings || {}) : [];
    const liveReadingsRow =
      liveParts.length > 0
        ? el("p", { className: "meta-row tabular" }, [
            el("span", { className: "tag ready", textContent: liveParts.join(" · ") }),
          ])
        : null;

    const isWarm = warmMacs.has(entry.mac.toUpperCase());
    const warmPip = el("span", { className: "card-warm-pip", "data-warm-pip": entry.mac.toUpperCase(), ...(isWarm ? {} : { hidden: "" }) }, [
      el("span", { className: "status-dot ok", "aria-hidden": "true" }),
      el("span", { textContent: "Warm" }),
    ]);
    const card = el("li", { className: "card", "data-device-mac": entry.mac.toUpperCase() }, [
      el("div", { className: "card-top" }, [
        el("div", {}, [
          el("h3", { textContent: headingText }),
          el("p", { className: "meta-row" }, [
            el("code", { textContent: name }),
            el("code", { textContent: entry.mac }),
            warmPip,
          ]),
        ]),
        el("span", {
          className: "tag ready",
          textContent: driverMeta ? driverMeta.name : entry.driver,
          title: driverMeta ? driverMeta.name : entry.driver,
        }),
      ]),
      liveReadingsRow,
      buildCommandControls(name, driverMeta, cardNoteEl),
      cardNoteEl,
      el("div", { className: "card-footer" }, [
        apiBtn,
        el("div", { className: "footer-btn-group" }, [battBtn, editBtn, delBtn]),
      ]),
    ]);
    grid.append(card);
  }
  container.append(grid);
};

const performRemoveDevice = async (deviceName, unpairMac = "") => {
  try {
    let unpairWarning = "";
    let remoteUnpaired = true;
    if (unpairMac) {
      try {
        const res = await apiFetch(`/homekit/pairings/${encodeURIComponent(unpairMac)}`, { method: "DELETE" });
        if (res && res.remote_unpaired === false) {
          remoteUnpaired = false;
        }
      } catch (unpairErr) {
        unpairWarning = unpairErr.message || "HomeKit unpair failed";
      }
    }
    await apiFetch(`/devices/${encodeURIComponent(deviceName)}`, { method: "DELETE" });
    if (unpairWarning) {
      showBanner(
        `Removed ${deviceName}, but HomeKit unpair failed (${unpairWarning}). Unpair it from Pair HomeKit lock.`,
        "error"
      );
    } else if (unpairMac && !remoteUnpaired) {
      showBanner(
        `Removed ${deviceName} and deleted local HomeKit key (lock was unreachable over BLE; factory-reset lock if re-pairing).`,
        "ok"
      );
    } else {
      showBanner(
        unpairMac ? `Removed and unpaired ${deviceName}` : `Removed ${deviceName}`,
        "ok"
      );
    }
    await Promise.all([
      hub.refreshDevicesAndDrivers(),
      hub.refreshAutomations(),
      hub.refreshWebhooks(),
    ]);
    for (const dev of state.scannedDevices) {
      if (dev.fingerprint.already_registered === deviceName) {
        dev.fingerprint.already_registered = null;
      }
    }
    hub.renderScanResults();
    const heading = document.getElementById("my-devices-heading");
    if (heading) heading.focus({ preventScroll: true });
  } catch (err) {
    showBanner(err.message, "error");
  }
};

// --- Integration Snippets Modal ---
const makeSnippetBlock = (idPrefix, title, codeText) => {
  const capId = `${idPrefix}-caption`;
  const copyBtn = el("button", { type: "button", className: "compact", textContent: "Copy" });
  copyBtn.addEventListener("click", async () => {
    const ok = await copyText(codeText);
    copyBtn.textContent = ok ? "Copied" : "Select text manually";
    setTimeout(() => {
      copyBtn.textContent = "Copy";
    }, 1500);
  });
  return el("figure", { className: "snippet" }, [
    el("figcaption", { id: capId }, [el("span", { textContent: title }), copyBtn]),
    el("pre", { role: "region", "aria-labelledby": capId, tabindex: "0" }, [
      el("code", { textContent: codeText }),
    ]),
  ]);
};

const sampleParamsForCommand = (cmdDesc) => {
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

const renderIntegrationSnippets = () => {
  const ctx = state.integrateContext;
  if (!ctx) return;
  const { name, driverMeta } = ctx;
  const cmdName = document.getElementById("integrate-cmd-select").value;
  const cmdDesc = driverMeta && driverMeta.commands ? driverMeta.commands[cmdName] : null;
  const sampleBody = sampleParamsForCommand(cmdDesc);

  const origin = window.location.origin;
  const url = `${origin}/devices/${name}/${cmdName}`;
  const authRequired = Boolean(state.health && state.health.auth_required);
  const mqttPrefix = (state.health && state.health.mqtt_prefix) || "dieengs";

  const wrap = document.getElementById("integrate-snippets");
  wrap.replaceChildren();

  const shortcutsSteps = [
    `1. Open Apple Shortcuts -> New Shortcut -> Add Action -> "Get Contents of URL"`,
    `2. URL: ${url}`,
    `3. Method: POST`,
  ];
  if (authRequired) {
    shortcutsSteps.push(`4. Headers -> Add "Authorization" : "Bearer <YOUR_DIEENGS_API_KEY>"`);
  }
  if (sampleBody) {
    shortcutsSteps.push(`5. Request Body: JSON -> ${JSON.stringify(sampleBody)}`);
  }

  const curlLines = [`curl -X POST "${url}"`];
  if (authRequired) curlLines.push(`  -H "Authorization: Bearer $DIEENGS_API_KEY"`);
  if (sampleBody) {
    curlLines.push(`  -H "Content-Type: application/json"`);
    curlLines.push(`  -d '${JSON.stringify(sampleBody)}'`);
  }

  const mqttPayload = sampleBody
    ? JSON.stringify({ command: cmdName, params: sampleBody })
    : cmdName;
  const mqttLines = [
    `Topic:   ${mqttPrefix}/${name}/set`,
    `Payload: ${mqttPayload}`,
    `Result:  ${mqttPrefix}/${name}/result`,
  ].join("\n");

  wrap.append(
    makeSnippetBlock("snip-shortcuts", "Apple Shortcuts and Siri", shortcutsSteps.join("\n")),
    makeSnippetBlock("snip-curl", "HTTP curl", curlLines.join(" \\\n")),
    makeSnippetBlock("snip-mqtt", "MQTT topic and payload", mqttLines)
  );
};

const renderWebhooksForDevice = (deviceName) => {
  const listWrap = document.getElementById("integrate-webhooks-list");
  listWrap.replaceChildren();
  const matching = Object.entries(state.webhooks).filter(([, wh]) => wh.device === deviceName);
  if (matching.length === 0) return;
  const list = el("ul", { className: "custom-drv-list" });
  for (const [tok, wh] of matching) {
    const hookUrl = `${window.location.origin}/hooks/${tok}`;
    const copyBtn = el("button", { type: "button", className: "compact", textContent: "Copy URL" });
    copyBtn.addEventListener("click", async () => {
      const ok = await copyText(hookUrl);
      copyBtn.textContent = ok ? "Copied" : "Copy failed";
      setTimeout(() => { copyBtn.textContent = "Copy URL"; }, 1500);
    });
    const revBtn = el("button", { type: "button", className: "compact danger", textContent: "Revoke" });
    revBtn.addEventListener("click", async () => {
      setDialogAlert("integrate-dialog-alert", "");
      revBtn.disabled = true;
      try {
        await apiFetch(`/webhooks/${encodeURIComponent(tok)}`, { method: "DELETE" });
        await hub.refreshWebhooks();
        renderWebhooksForDevice(deviceName);
        const statusEl = document.getElementById("integrate-dialog-status");
        statusEl.textContent = "Revoked Shortcut link";
        statusEl.hidden = false;
      } catch (err) {
        setDialogAlert("integrate-dialog-alert", err.message);
      } finally {
        revBtn.disabled = false;
      }
    });
    list.append(
      el("li", { className: "custom-drv-item" }, [
        el("span", { textContent: `${wh.command} -> ${hookUrl}` }),
        el("div", { className: "footer-btn-group" }, [copyBtn, revBtn]),
      ])
    );
  }
  listWrap.append(list);
};

const openIntegrationDialog = (name, entry, driverMeta) => {
  state.integrateContext = { name, entry, driverMeta };
  setDialogAlert("integrate-dialog-alert", "");
  const statusEl = document.getElementById("integrate-dialog-status");
  statusEl.textContent = "";
  statusEl.hidden = true;
  document.getElementById("integrate-subtitle").textContent =
    `Trigger ${entry.description || name} (${name}) from iPhone Shortcuts, Home Assistant, scripts, or MQTT.`;

  const isLocal = ["localhost", "127.0.0.1", "::1"].includes(window.location.hostname);
  document.getElementById("integrate-localhost-note").hidden = !isLocal;

  const cmdSelect = document.getElementById("integrate-cmd-select");
  cmdSelect.replaceChildren();
  const cmds = driverMeta && driverMeta.commands ? Object.keys(driverMeta.commands) : ["press"];
  for (const c of cmds) {
    cmdSelect.append(el("option", { value: c, textContent: c }));
  }
  renderWebhooksForDevice(name);
  renderIntegrationSnippets();
  openModal("integrate-dialog");
};

document.getElementById("btn-create-webhook").addEventListener("click", async () => {
  const ctx = state.integrateContext;
  if (!ctx) return;
  setDialogAlert("integrate-dialog-alert", "");
  const statusEl = document.getElementById("integrate-dialog-status");
  const cmdName = document.getElementById("integrate-cmd-select").value;
  const cmdDesc = ctx.driverMeta && ctx.driverMeta.commands ? ctx.driverMeta.commands[cmdName] : null;
  const params = sampleParamsForCommand(cmdDesc) || {};
  const btn = document.getElementById("btn-create-webhook");
  btn.disabled = true;
  try {
    const res = await apiFetch("/webhooks", {
      method: "POST",
      body: JSON.stringify({ device: ctx.name, command: cmdName, params, label: `${ctx.name} ${cmdName}` }),
    });
    await hub.refreshWebhooks();
    renderWebhooksForDevice(ctx.name);
    const copied = await copyText(`${window.location.origin}${res.path}`);
    statusEl.textContent = copied
      ? `Created and copied 1-URL link for ${ctx.name}/${cmdName}`
      : `Created 1-URL link for ${ctx.name}/${cmdName}`;
    statusEl.hidden = false;
  } catch (err) {
    setDialogAlert("integrate-dialog-alert", err.message);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("integrate-cmd-select").addEventListener("change", renderIntegrationSnippets);

export const syncWarmPips = () => {
  const warmMacs = new Set(
    (state.health && state.health.ble_stats && state.health.ble_stats.warm_macs) || []
  );
  for (const pip of document.querySelectorAll("[data-warm-pip]")) {
    pip.hidden = !warmMacs.has(pip.dataset.warmPip || "");
  }
};

export {
  renderTelemetryStrip,
  renderHealth,
  renderDevices,
  performRemoveDevice,
  openIntegrationDialog,
};
