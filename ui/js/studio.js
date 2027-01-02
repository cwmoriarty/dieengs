import {
  apiFetch,
  copyText,
  el,
  hub,
  normalizeHexString,
  openModal,
  plural,
  setDialogAlert,
  showBanner,
  slugify,
  state,
  suggestMatchPrefix,
  syncAria,
} from "./core.js";

// --- Custom Device Studio ---
let cmdRowCounter = 0;

const syncStudioCommandRequired = () => {
  const hasSlider = Boolean(document.getElementById("slider-cmd-name").value.trim());
  const rows = [...document.querySelectorAll("#studio-cmd-list [data-cmd-row]")];
  for (let idx = 0; idx < rows.length; idx += 1) {
    const inputs = rows[idx].querySelectorAll("input");
    const cVal = inputs[0].value.trim();
    const hVal = inputs[1].value.trim();
    const bothEmpty = !cVal && !hVal;
    const req = hasSlider ? !bothEmpty : idx === 0 || !bothEmpty;
    inputs[0].required = req;
    inputs[1].required = req;
    if (!req) {
      syncAria(inputs[0]);
      syncAria(inputs[1]);
    }
  }
};

const refreshCommandRowRemoveState = () => {
  const rows = document.querySelectorAll("#studio-cmd-list [data-cmd-row]");
  for (const r of rows) {
    const btn = r.querySelector("[data-remove-cmd]");
    if (btn) btn.disabled = rows.length <= 1;
  }
  syncStudioCommandRequired();
};

const addStudioCommandRow = (cmdName = "", hexVal = "") => {
  cmdRowCounter += 1;
  const rowNum = cmdRowCounter;
  const cId = `studio-cmd-name-${rowNum}`;
  const hId = `studio-cmd-hex-${rowNum}`;
  const cErr = `studio-cmd-name-err-${rowNum}`;
  const hErr = `studio-cmd-hex-err-${rowNum}`;

  const nameInput = el("input", {
    type: "text",
    id: cId,
    name: `cmd_name_${rowNum}`,
    value: cmdName,
    placeholder: "press",
    required: "",
    pattern: "[a-z0-9][a-z0-9_\\-]*",
    autocorrect: "off",
    autocapitalize: "none",
    spellcheck: "false",
    "data-error": cErr,
  });
  const hexInput = el("input", {
    type: "text",
    id: hId,
    name: `cmd_hex_${rowNum}`,
    value: hexVal,
    placeholder: "570100",
    required: "",
    pattern: "(0[xX])?[0-9a-fA-F]{2}([\\s:\\-]*[0-9a-fA-F]{2})*",
    autocorrect: "off",
    autocapitalize: "none",
    spellcheck: "false",
    "data-error": hErr,
  });
  syncAria(nameInput);
  syncAria(hexInput);
  nameInput.addEventListener("input", syncStudioCommandRequired);
  hexInput.addEventListener("input", syncStudioCommandRequired);

  const removeBtn = el("button", {
    type: "button",
    className: "compact danger",
    textContent: "Remove",
    "data-remove-cmd": "1",
    "aria-label": `Remove command row ${rowNum}`,
  });

  const row = el("li", { className: "cmd-row", "data-cmd-row": "1" }, [
    el("div", { className: "field", style: "margin-block-end:0;" }, [
      el("label", { for: cId, className: "visually-hidden", textContent: `Command name ${rowNum}` }),
      nameInput,
      el("div", { id: cErr, className: "error-msg" }, [
        el("span", { role: "img", "aria-label": "Error", textContent: "Error" }),
        el("span", { textContent: "Use lowercase letters, numbers, _ or -." }),
      ]),
    ]),
    el("div", { className: "field", style: "margin-block-end:0;" }, [
      el("label", { for: hId, className: "visually-hidden", textContent: `Hex payload ${rowNum}` }),
      hexInput,
      el("div", { id: hErr, className: "error-msg" }, [
        el("span", { role: "img", "aria-label": "Error", textContent: "Error" }),
        el("span", { textContent: "Enter even-length hex bytes such as 570100." }),
      ]),
    ]),
    removeBtn,
  ]);

  removeBtn.addEventListener("click", () => {
    if (document.querySelectorAll("#studio-cmd-list [data-cmd-row]").length > 1) {
      row.remove();
      refreshCommandRowRemoveState();
    }
  });
  document.getElementById("studio-cmd-list").append(row);
  refreshCommandRowRemoveState();
};

const renderCustomDriversInStudio = () => {
  const wrap = document.getElementById("studio-custom-profiles-wrap");
  const list = document.getElementById("studio-custom-profiles-list");
  list.replaceChildren();
  const customDrivers = state.drivers.filter((d) => d.custom);
  if (customDrivers.length === 0) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  for (const drv of customDrivers) {
    const delBtn = el("button", {
      type: "button",
      className: "compact danger",
      textContent: "Delete",
      "aria-label": `Delete profile ${drv.name}`,
    });
    delBtn.addEventListener("click", async () => {
      setDialogAlert("studio-dialog-alert", "");
      delBtn.disabled = true;
      try {
        await apiFetch(`/drivers/yaml/${encodeURIComponent(drv.id)}`, { method: "DELETE" });
        await hub.refreshDevicesAndDrivers();
        renderCustomDriversInStudio();
      } catch (err) {
        setDialogAlert("studio-dialog-alert", err.message);
      } finally {
        delBtn.disabled = false;
      }
    });
    list.append(
      el("li", { className: "custom-drv-item" }, [
        el("span", { textContent: `${drv.name} (${drv.id})` }),
        delBtn,
      ])
    );
  }
};

const openStudioDialog = (scannedItem = null) => {
  setDialogAlert("studio-dialog-alert", "");
  document.getElementById("studio-form").reset();
  document.getElementById("gatt-results").replaceChildren();
  document.getElementById("studio-test-status").textContent = "";
  document.getElementById("studio-yaml-preview-wrap").hidden = true;
  document.getElementById("studio-cmd-list").replaceChildren();
  const alsoSave = document.getElementById("studio-also-save-device");

  if (scannedItem) {
    document.getElementById("studio-mac").value = scannedItem.mac || "";
    const baseTitle = scannedItem.name || scannedItem.fingerprint.product || "Custom BLE device";
    document.getElementById("studio-driver-name").value = baseTitle;
    document.getElementById("studio-driver-id").value = slugify(baseTitle);
    document.getElementById("studio-match-prefix").value = suggestMatchPrefix(scannedItem.name);
    alsoSave.checked = true;
  } else {
    document.getElementById("studio-mac").value = "";
    document.getElementById("studio-driver-name").value = "";
    document.getElementById("studio-driver-id").value = "";
    document.getElementById("studio-match-prefix").value = "";
    alsoSave.checked = false;
  }
  document.getElementById("studio-char-uuid").value = "";
  document.getElementById("studio-response").checked = false;
  document.getElementById("studio-test-hex").value = "";
  document.getElementById("studio-notify-uuid").value = "";
  document.getElementById("studio-notify-log").textContent = "";
  document.getElementById("slider-cmd-name").value = "";
  document.getElementById("slider-prefix-hex").value = "";
  document.getElementById("slider-suffix-hex").value = "";
  document.getElementById("slider-min").value = "0";
  document.getElementById("slider-max").value = "100";
  addStudioCommandRow("press", "");
  renderCustomDriversInStudio();
  openModal("studio-dialog");
};

document.getElementById("btn-open-studio").addEventListener("click", () => openStudioDialog(null));
document.getElementById("btn-add-cmd-row").addEventListener("click", () => addStudioCommandRow("", ""));
document.getElementById("slider-cmd-name").addEventListener("input", syncStudioCommandRequired);

document.getElementById("btn-inspect-gatt").addEventListener("click", async () => {
  setDialogAlert("studio-dialog-alert", "");
  const macInput = document.getElementById("studio-mac");
  const mac = macInput.value.trim();
  if (!mac) {
    setDialogAlert("studio-dialog-alert", "Enter a Bluetooth address to inspect its GATT services.");
    macInput.focus();
    return;
  }
  const btn = document.getElementById("btn-inspect-gatt");
  const out = document.getElementById("gatt-results");
  btn.disabled = true;
  btn.textContent = "Connecting…";
  out.replaceChildren(el("p", { className: "meta-row", textContent: `Connecting to ${mac}…` }));

  try {
    const info = await apiFetch(`/explore/${encodeURIComponent(mac)}`);
    out.replaceChildren();
    const writable = info.writable_characteristics || [];
    const notifiable = info.notify_characteristics || [];
    const readable = info.readable_characteristics || [];
    const totalServices = (info.services || []).length;
    if (notifiable.length > 0 && !document.getElementById("studio-notify-uuid").value) {
      document.getElementById("studio-notify-uuid").value = notifiable[0].uuid;
    }
    if (writable.length === 0) {
      out.append(
        el("p", {
          className: "meta-row",
          textContent: `Connected in ${Math.round(info.duration_ms)} ms across ${plural(totalServices, "GATT service")}, with 0 writable, ${plural(readable.length, "readable")}, and ${plural(notifiable.length, "notify characteristic")}.`,
        })
      );
    } else {
      out.append(
        el("p", {
          className: "meta-row",
          textContent: `Found ${plural(writable.length, "writable characteristic")} in ${Math.round(info.duration_ms)} ms — select one:`,
        })
      );
      const list = el("ul", { className: "char-pills" });
      for (const ch of writable) {
        const props = ch.properties || [];
        const prefersResp = props.includes("write") && !props.includes("write-without-response");
        const pill = el("button", {
          type: "button",
          className: "compact",
          textContent: `${ch.uuid} (${props.join(", ")})`,
        });
        pill.addEventListener("click", () => {
          document.getElementById("studio-char-uuid").value = ch.uuid;
          document.getElementById("studio-response").checked = prefersResp;
          syncAria(document.getElementById("studio-char-uuid"));
        });
        list.append(el("li", {}, [pill]));
      }
      out.append(list);
      if (!document.getElementById("studio-char-uuid").value) {
        const first = writable[0];
        document.getElementById("studio-char-uuid").value = first.uuid;
        document.getElementById("studio-response").checked =
          (first.properties || []).includes("write") &&
          !(first.properties || []).includes("write-without-response");
      }
    }
    if (readable.length > 0) {
      out.append(
        el("p", {
          className: "meta-row",
          textContent: `Readable characteristics (${readable.length}) — tap to read live value:`,
        })
      );
      const readLog = el("div", { className: "gatt-read-log tabular", role: "status", "aria-live": "polite" });
      const rList = el("ul", { className: "char-pills" });
      for (const ch of readable) {
        const rPill = el("button", {
          type: "button",
          className: "compact",
          textContent: `Read ${ch.uuid.slice(0, 8)}${ch.description ? ` (${ch.description})` : ""}`,
        });
        rPill.addEventListener("click", async () => {
          rPill.disabled = true;
          try {
            const res = await apiFetch(`/explore/${encodeURIComponent(mac)}/read`, {
              method: "POST",
              body: JSON.stringify({ characteristic_uuid: ch.uuid }),
            });
            const decoded = [
              `0x${res.payload_hex || ""}`,
              res.utf8 ? `"${res.utf8}"` : null,
              res.uint8 !== null && res.uint8 !== undefined ? `uint8=${res.uint8}` : null,
              res.uint16_le !== null && res.uint16_le !== undefined ? `uint16=${res.uint16_le}` : null,
            ]
              .filter(Boolean)
              .join(" · ");
            readLog.replaceChildren(
              el("div", { className: "gatt-read-row" }, [
                el("code", { textContent: ch.uuid }),
                el("span", { textContent: `${decoded} (${Math.round(res.duration_ms)} ms)` }),
              ])
            );
          } catch (err) {
            readLog.textContent = `Read failed: ${err.message}`;
          } finally {
            rPill.disabled = false;
          }
        });
        rList.append(el("li", {}, [rPill]));
      }
      out.append(rList, readLog);
    }
    if (notifiable.length > 0) {
      out.append(
        el("p", {
          className: "meta-row",
          textContent: `Notify characteristics (${notifiable.length}) — tap to fill live listener:`,
        })
      );
      const nList = el("ul", { className: "char-pills" });
      for (const ch of notifiable) {
        const nPill = el("button", {
          type: "button",
          className: "compact",
          textContent: `${ch.uuid} (${(ch.properties || []).join(", ")})`,
        });
        nPill.addEventListener("click", () => {
          document.getElementById("studio-notify-uuid").value = ch.uuid;
        });
        nList.append(el("li", {}, [nPill]));
      }
      out.append(nList);
    }
  } catch (err) {
    out.replaceChildren(el("p", { className: "meta-row", textContent: `Inspect failed: ${err.message}` }));
  } finally {
    btn.disabled = false;
    btn.textContent = "Inspect GATT";
  }
});

document.getElementById("btn-listen-notify").addEventListener("click", async () => {
  const mac = document.getElementById("studio-mac").value.trim();
  const notifyUuid = document.getElementById("studio-notify-uuid").value.trim();
  const logEl = document.getElementById("studio-notify-log");
  if (!mac || !notifyUuid) {
    logEl.textContent = "Enter Bluetooth address and notify characteristic UUID first.";
    return;
  }
  const btn = document.getElementById("btn-listen-notify");
  btn.disabled = true;
  logEl.textContent = "Listening for live notifications (5s)…";
  try {
    const listenPayload = {
      characteristic_uuid: notifyUuid,
      duration: 5.0,
      response: document.getElementById("studio-response").checked,
    };
    const writeUuid = document.getElementById("studio-char-uuid").value.trim();
    const writeHex = document.getElementById("studio-test-hex").value.trim();
    if (writeUuid && writeHex) {
      listenPayload.write_uuid = writeUuid;
      listenPayload.write_payload_hex = writeHex;
    }
    const res = await apiFetch(`/explore/${encodeURIComponent(mac)}/listen`, {
      method: "POST",
      body: JSON.stringify(listenPayload),
    });
    if (res.count === 0) {
      logEl.textContent = `No notifications received in ${Math.round(res.duration_ms)} ms.`;
    } else {
      const pkts = res.packets.map((p) => `${p.offset_ms}ms: ${p.payload_hex}`).join(" | ");
      logEl.textContent = `Captured ${plural(res.count, "packet")}: ${pkts}`;
    }
  } catch (err) {
    logEl.textContent = `Listen error: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-test-raw").addEventListener("click", async () => {
  const mac = document.getElementById("studio-mac").value.trim();
  const uuid = document.getElementById("studio-char-uuid").value.trim();
  const hex = document.getElementById("studio-test-hex").value.trim();
  const response = document.getElementById("studio-response").checked;
  const statusLine = document.getElementById("studio-test-status");
  if (!mac || !uuid || !hex) {
    statusLine.textContent = "Enter Bluetooth address, characteristic UUID, and test hex bytes first.";
    return;
  }
  const btn = document.getElementById("btn-test-raw");
  btn.disabled = true;
  statusLine.textContent = "Sending GATT write…";
  try {
    const res = await apiFetch("/raw", {
      method: "POST",
      body: JSON.stringify({
        mac,
        characteristic_uuid: uuid,
        payload_hex: hex,
        response,
      }),
    });
    statusLine.textContent = `Write succeeded in ${Math.round(res.duration_ms)} ms (${res.payloads_hex.join(", ")})`;
  } catch (err) {
    statusLine.textContent = `Write error: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-add-tested-cmd").addEventListener("click", () => {
  const cleanHex = normalizeHexString(document.getElementById("studio-test-hex").value);
  if (!cleanHex) return;
  const rows = document.querySelectorAll("#studio-cmd-list [data-cmd-row]");
  for (const r of rows) {
    const inputs = r.querySelectorAll("input");
    if (inputs[1] && !inputs[1].value.trim()) {
      inputs[1].value = cleanHex;
      syncAria(inputs[1]);
      return;
    }
  }
  addStudioCommandRow(`cmd_${rows.length + 1}`, cleanHex);
});

document.getElementById("btn-copy-yaml").addEventListener("click", async () => {
  const txt = document.getElementById("studio-yaml-code").textContent || "";
  if (!txt) return;
  const ok = await copyText(txt);
  const btn = document.getElementById("btn-copy-yaml");
  btn.textContent = ok ? "Copied YAML" : "Select YAML manually";
  setTimeout(() => {
    btn.textContent = "Copy YAML";
  }, 1500);
});

document.getElementById("studio-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setDialogAlert("studio-dialog-alert", "");
  syncStudioCommandRequired();
  const form = e.currentTarget;
  const alsoSaveDevice = document.getElementById("studio-also-save-device").checked;
  const mac = document.getElementById("studio-mac").value.trim();

  if (alsoSaveDevice && !mac) {
    setDialogAlert(
      "studio-dialog-alert",
      "Enter a Bluetooth address or uncheck 'Also add this Bluetooth address to My devices'."
    );
    document.getElementById("studio-mac").focus();
    return;
  }
  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }

  const submitBtn = document.getElementById("studio-submit-btn");
  submitBtn.disabled = true;
  try {
    const driverId = document.getElementById("studio-driver-id").value.trim();
    const driverName = document.getElementById("studio-driver-name").value.trim();
    const charUuid = document.getElementById("studio-char-uuid").value.trim();
    const response = document.getElementById("studio-response").checked;
    const matchPrefix = document.getElementById("studio-match-prefix").value.trim();

    const commands = {};
    for (const row of document.querySelectorAll("#studio-cmd-list [data-cmd-row]")) {
      const inputs = row.querySelectorAll("input");
      const cName = inputs[0].value.trim();
      const cHex = normalizeHexString(inputs[1].value);
      if (cName && cHex) {
        if (Object.prototype.hasOwnProperty.call(commands, cName)) {
          setDialogAlert("studio-dialog-alert", `Duplicate command name '${cName}'. Use unique command names.`);
          return;
        }
        commands[cName] = { payload_hex: cHex };
      }
    }

    // Optional visual slider command builder -> templated hex YAML command
    const sliderCmd = document.getElementById("slider-cmd-name").value.trim();
    const sliderPrefix = normalizeHexString(document.getElementById("slider-prefix-hex").value);
    const sliderSuffix = normalizeHexString(document.getElementById("slider-suffix-hex").value);
    const hexByteRe = /^([0-9a-f]{2})*$/;
    if (!sliderCmd && (sliderPrefix || sliderSuffix)) {
      setDialogAlert("studio-dialog-alert", "Enter a slider command name or clear prefix/suffix hex.");
      document.getElementById("slider-cmd-name").focus();
      return;
    }
    if (sliderCmd) {
      if (!hexByteRe.test(sliderPrefix) || !hexByteRe.test(sliderSuffix)) {
        setDialogAlert("studio-dialog-alert", "Slider prefix and suffix must be even-length hex bytes.");
        return;
      }
      if (commands[sliderCmd]) {
        setDialogAlert("studio-dialog-alert", `Slider command '${sliderCmd}' collides with a static command of the same name.`);
        return;
      }
      const rawMin = document.getElementById("slider-min").value;
      const rawMax = document.getElementById("slider-max").value;
      const sMin = rawMin === "" ? 0 : parseInt(rawMin, 10);
      const sMax = rawMax === "" ? 100 : parseInt(rawMax, 10);
      if (!Number.isFinite(sMin) || !Number.isFinite(sMax) || sMin >= sMax) {
        setDialogAlert("studio-dialog-alert", "Slider min value must be less than max value.");
        return;
      }
      commands[sliderCmd] = {
        description: `Set ${sliderCmd} (${sMin}-${sMax})`,
        template_hex: `${sliderPrefix}{${sliderCmd}:02x}${sliderSuffix}`,
        params: {
          [sliderCmd]: { type: "int", min: sMin, max: sMax, default: Math.round((sMin + sMax) / 2) },
        },
      };
    }

    if (Object.keys(commands).length === 0) {
      setDialogAlert("studio-dialog-alert", "Add at least one named command or slider command.");
      return;
    }

    const profileBody = {
      id: driverId,
      name: driverName,
      vendor: "Custom",
      characteristic_uuid: charUuid,
      response,
      match: matchPrefix ? { name_prefixes: [matchPrefix] } : {},
      commands,
    };

    const drvRes = await apiFetch("/drivers/yaml", {
      method: "POST",
      body: JSON.stringify(profileBody),
    });

    let savedDeviceNote = "";
    if (alsoSaveDevice && mac) {
      const usedNames = new Set(Object.keys(state.devices));
      let devName = slugify(driverId);
      let suffix = 2;
      while (usedNames.has(devName) && state.devices[devName].mac.toUpperCase() !== mac.toUpperCase()) {
        devName = `${slugify(driverId)}_${suffix}`;
        suffix += 1;
      }
      await apiFetch("/devices", {
        method: "POST",
        body: JSON.stringify({
          name: devName,
          mac,
          driver: driverId,
          description: driverName,
          overwrite: true,
        }),
      });
      savedDeviceNote = ` and added ${devName}`;
      for (const dev of state.scannedDevices) {
        if (dev.mac.toUpperCase() === mac.toUpperCase()) {
          dev.fingerprint.already_registered = devName;
        }
      }
      hub.renderScanResults();
    }

    await hub.refreshDevicesAndDrivers();
    renderCustomDriversInStudio();
    document.getElementById("studio-yaml-code").textContent = drvRes.yaml || "";
    document.getElementById("studio-yaml-preview-wrap").hidden = false;
    showBanner(`Saved profile ${driverId}${savedDeviceNote}`, "ok");
  } catch (err) {
    setDialogAlert("studio-dialog-alert", err.message);
  } finally {
    submitBtn.disabled = false;
  }
});

// --- Viral 1-Click Share YAML Profile to GitHub ---
const shareGhBtn = document.getElementById("btn-share-yaml-gh");
if (shareGhBtn) {
  shareGhBtn.addEventListener("click", () => {
    const yamlText = (document.getElementById("studio-yaml-code")?.textContent || "").trim();
    if (!yamlText) return;
    const driverId = (document.getElementById("studio-driver-id")?.value || "custom_ble").trim();
    const title = `Add BLE driver profile: ${driverId}`;
    const body = `Generated in DieEngs GATT Studio:\n\n\`\`\`yaml\n${yamlText}\n\`\`\`\n`;
    const url = `https://github.com/cwmoriarty/dieengs/issues/new?title=${encodeURIComponent(title)}&body=${encodeURIComponent(body)}`;
    window.open(url, "_blank", "noopener");
  });
}

export { openStudioDialog, renderCustomDriversInStudio };
