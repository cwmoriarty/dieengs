import {
  apiFetch,
  el,
  hub,
  openModal,
  plural,
  sampleParamsForCommand,
  sentenceCase,
  setDialogAlert,
  showBanner,
  slugify,
  state,
} from "./core.js";

// --- Scenes and Schedules UI ---
const renderAutomations = () => {
  const section = document.getElementById("automations-section");
  const wrap = document.getElementById("automations-container");
  wrap.replaceChildren();
  const sceneEntries = Object.entries(state.scenes);
  const schedEntries = Object.entries(state.schedules);
  const hasDevices = Object.keys(state.devices).length > 0;

  if (!hasDevices && sceneEntries.length === 0 && schedEntries.length === 0) {
    if (section) section.hidden = true;
    return;
  }
  if (section) section.hidden = false;

  if (sceneEntries.length === 0 && schedEntries.length === 0) {
    return;
  }

  const grid = el("ul", { className: "card-grid" });
  for (const [sName, scene] of sceneEntries) {
    const sceneTitle = scene.label || sentenceCase(sName);
    const runBtn = el("button", {
      type: "button",
      className: "primary compact",
      textContent: "Run scene",
      "aria-label": `Run scene ${sceneTitle}`,
    });
    runBtn.addEventListener("click", async () => {
      runBtn.disabled = true;
      try {
        const res = await apiFetch(`/scenes/${encodeURIComponent(sName)}/run`, { method: "POST" });
        showBanner(`Ran scene ${scene.label || sName} (${plural(res.steps.length, "step")})`, "ok");
      } catch (err) {
        showBanner(err.message, "error");
      } finally {
        runBtn.disabled = false;
      }
    });
    const delBtn = el("button", {
      type: "button",
      className: "compact danger",
      textContent: "Delete",
      "aria-label": `Delete scene ${sceneTitle}`,
    });
    delBtn.addEventListener("click", async () => {
      delBtn.disabled = true;
      try {
        await apiFetch(`/scenes/${encodeURIComponent(sName)}`, { method: "DELETE" });
        await hub.refreshAutomations();
      } catch (err) {
        showBanner(err.message, "error");
        delBtn.disabled = false;
      }
    });
    const summary = (scene.steps || []).map((st) => `${st.device}.${st.command}`).join(" \u2192 ");
    grid.append(
      el("li", { className: "card" }, [
        el("div", { className: "card-top" }, [
          el("div", {}, [
            el("h3", { textContent: sceneTitle }),
            el("p", { className: "meta-row", textContent: summary }),
          ]),
          el("span", { className: "tag", textContent: "Scene" }),
        ]),
        el("div", { className: "card-footer" }, [runBtn, delBtn]),
      ])
    );
  }

  for (const [sid, sched] of schedEntries) {
    const schedTitle = sched.label || sentenceCase(sid);
    const toggleBtn = el("button", {
      type: "button",
      className: "compact",
      textContent: sched.enabled ? "Pause" : "Resume",
      "aria-label": `${sched.enabled ? "Pause" : "Resume"} schedule ${schedTitle}`,
    });
    toggleBtn.addEventListener("click", async () => {
      toggleBtn.disabled = true;
      try {
        await apiFetch(`/schedules/${encodeURIComponent(sid)}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: !sched.enabled }),
        });
        await hub.refreshAutomations();
      } catch (err) {
        showBanner(err.message, "error");
        toggleBtn.disabled = false;
      }
    });
    const delBtn = el("button", {
      type: "button",
      className: "compact danger",
      textContent: "Delete",
      "aria-label": `Delete schedule ${schedTitle}`,
    });
    delBtn.addEventListener("click", async () => {
      delBtn.disabled = true;
      try {
        await apiFetch(`/schedules/${encodeURIComponent(sid)}`, { method: "DELETE" });
        await hub.refreshAutomations();
      } catch (err) {
        showBanner(err.message, "error");
        delBtn.disabled = false;
      }
    });
    const targetDesc =
      sched.target_type === "scene" ? `Scene: ${sched.target}` : `${sched.target} · ${sched.command}`;
    grid.append(
      el("li", { className: "card" }, [
        el("div", { className: "card-top" }, [
          el("div", {}, [
            el("h3", { textContent: schedTitle }),
            el("p", {
              className: "meta-row tabular",
              textContent: `${sched.time} (${(sched.days || []).join(", ")}) · ${targetDesc}`,
            }),
          ]),
          el("span", {
            className: sched.enabled ? "tag ready" : "tag",
            textContent: sched.enabled ? "Active" : "Paused",
          }),
        ]),
        el("div", { className: "card-footer" }, [toggleBtn, delBtn]),
      ])
    );
  }
  wrap.append(grid);
};

const refreshSceneStepRemoveState = () => {
  const rows = document.querySelectorAll("#scene-steps-list [data-scene-step]");
  for (const r of rows) {
    const btn = r.querySelector("[data-remove-step]");
    if (btn) btn.disabled = rows.length <= 1;
  }
};

let sceneStepCounter = 0;
const addSceneStepRow = () => {
  sceneStepCounter += 1;
  const stepNum = sceneStepCounter;
  const list = document.getElementById("scene-steps-list");
  const devNames = Object.keys(state.devices);
  const devSel = el("select", {
    id: `scene-step-dev-${stepNum}`,
    name: `step_device_${stepNum}`,
    "aria-label": `Step ${stepNum} device`,
  });
  for (const dn of devNames) devSel.append(el("option", { value: dn, textContent: dn }));
  const cmdSel = el("select", {
    id: `scene-step-cmd-${stepNum}`,
    name: `step_command_${stepNum}`,
    "aria-label": `Step ${stepNum} command`,
  });
  const fillCmds = () => {
    cmdSel.replaceChildren();
    const entry = state.devices[devSel.value];
    const drv = entry && state.driverMap.get(entry.driver);
    for (const c of drv ? Object.keys(drv.commands) : []) {
      cmdSel.append(el("option", { value: c, textContent: c }));
    }
  };
  devSel.addEventListener("change", fillCmds);
  fillCmds();
  const rmBtn = el("button", {
    type: "button",
    className: "compact danger",
    textContent: "Remove",
    "data-remove-step": "1",
    "aria-label": `Remove step ${stepNum}`,
  });
  const row = el("li", { className: "cmd-row", "data-scene-step": "1" }, [devSel, cmdSel, rmBtn]);
  rmBtn.addEventListener("click", () => {
    if (list.querySelectorAll("[data-scene-step]").length > 1) {
      row.remove();
      refreshSceneStepRemoveState();
    }
  });
  list.append(row);
  refreshSceneStepRemoveState();
};

document.getElementById("btn-new-scene").addEventListener("click", () => {
  if (Object.keys(state.devices).length === 0) {
    showBanner("Add at least one device before creating a scene.", "error");
    return;
  }
  setDialogAlert("scene-dialog-alert", "");
  document.getElementById("scene-form").reset();
  document.getElementById("scene-label").value = "";
  const slugInput = document.getElementById("scene-name");
  slugInput.value = "";
  delete slugInput.dataset.edited;
  document.getElementById("scene-steps-list").replaceChildren();
  sceneStepCounter = 0;
  addSceneStepRow();
  openModal("scene-dialog");
});

document.getElementById("btn-add-scene-step").addEventListener("click", addSceneStepRow);

document.getElementById("scene-label").addEventListener("input", (e) => {
  const slugInput = document.getElementById("scene-name");
  if (!slugInput.dataset.edited) slugInput.value = slugify(e.target.value);
});
document.getElementById("scene-name").addEventListener("input", (e) => {
  e.target.dataset.edited = "1";
});

document.getElementById("scene-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setDialogAlert("scene-dialog-alert", "");
  const form = e.currentTarget;
  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }
  const submitBtn = document.getElementById("scene-submit-btn");
  submitBtn.disabled = true;
  const steps = [];
  for (const r of document.querySelectorAll("#scene-steps-list [data-scene-step]")) {
    const selects = r.querySelectorAll("select");
    const dName = selects[0].value;
    const cName = selects[1].value;
    if (dName && cName) {
      const devEntry = state.devices[dName];
      const drvMeta = devEntry && state.driverMap.get(devEntry.driver);
      const cmdDesc = drvMeta && drvMeta.commands ? drvMeta.commands[cName] : null;
      steps.push({ device: dName, command: cName, params: sampleParamsForCommand(cmdDesc) || {} });
    }
  }
  try {
    await apiFetch("/scenes", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("scene-name").value.trim(),
        label: document.getElementById("scene-label").value.trim(),
        steps,
      }),
    });
    document.getElementById("scene-dialog").close();
    await hub.refreshAutomations();
  } catch (err) {
    setDialogAlert("scene-dialog-alert", err.message);
  } finally {
    submitBtn.disabled = false;
  }
});

const populateScheduleCommands = () => {
  const targetVal = document.getElementById("sched-target").value;
  const cmdWrap = document.getElementById("sched-cmd-wrap");
  const cmdSel = document.getElementById("sched-command");
  cmdSel.replaceChildren();
  if (targetVal.startsWith("scene:")) {
    cmdWrap.hidden = true;
    return;
  }
  cmdWrap.hidden = false;
  const devName = targetVal.replace(/^device:/, "");
  const entry = state.devices[devName];
  const drv = entry && state.driverMap.get(entry.driver);
  for (const c of drv ? Object.keys(drv.commands) : []) {
    cmdSel.append(el("option", { value: c, textContent: c }));
  }
};

document.getElementById("sched-target").addEventListener("change", populateScheduleCommands);

document.getElementById("btn-new-schedule").addEventListener("click", () => {
  const devNames = Object.keys(state.devices);
  const sceneNames = Object.keys(state.scenes);
  if (devNames.length === 0 && sceneNames.length === 0) {
    showBanner("Add at least one device or scene before creating a schedule.", "error");
    return;
  }
  setDialogAlert("schedule-dialog-alert", "");
  document.getElementById("schedule-form").reset();
  document.getElementById("sched-label").value = "";
  document.getElementById("sched-time").value = "07:00";
  for (const cb of document.querySelectorAll("#sched-days-group input[type='checkbox']")) {
    cb.checked = true;
  }
  const targetSel = document.getElementById("sched-target");
  targetSel.replaceChildren();
  for (const dn of devNames) targetSel.append(el("option", { value: `device:${dn}`, textContent: `Device: ${dn}` }));
  for (const sn of sceneNames) targetSel.append(el("option", { value: `scene:${sn}`, textContent: `Scene: ${sn}` }));
  populateScheduleCommands();
  openModal("schedule-dialog");
});

document.getElementById("schedule-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setDialogAlert("schedule-dialog-alert", "");
  const form = e.currentTarget;
  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }
  const days = [...document.querySelectorAll("#sched-days-group input:checked")].map((cb) => cb.value);
  if (days.length === 0) {
    setDialogAlert("schedule-dialog-alert", "Select at least one day of the week.");
    return;
  }
  const submitBtn = document.getElementById("schedule-submit-btn");
  submitBtn.disabled = true;
  const label = document.getElementById("sched-label").value.trim();
  const targetRaw = document.getElementById("sched-target").value;
  const isScene = targetRaw.startsWith("scene:");
  const targetSlug = targetRaw.replace(/^(device|scene):/, "");
  const cmdName = isScene ? null : document.getElementById("sched-command").value;
  let cmdParams = {};
  if (!isScene && cmdName) {
    const devEntry = state.devices[targetSlug];
    const drvMeta = devEntry && state.driverMap.get(devEntry.driver);
    const cmdDesc = drvMeta && drvMeta.commands ? drvMeta.commands[cmdName] : null;
    cmdParams = sampleParamsForCommand(cmdDesc) || {};
  }
  let schedId = slugify(label);
  let idx = 2;
  while (Object.prototype.hasOwnProperty.call(state.schedules, schedId)) {
    schedId = `${slugify(label)}_${idx}`;
    idx += 1;
  }
  try {
    await apiFetch("/schedules", {
      method: "POST",
      body: JSON.stringify({
        id: schedId,
        label,
        time: document.getElementById("sched-time").value,
        days,
        target_type: isScene ? "scene" : "device",
        target: targetSlug,
        command: cmdName,
        params: cmdParams,
      }),
    });
    document.getElementById("schedule-dialog").close();
    await hub.refreshAutomations();
  } catch (err) {
    setDialogAlert("schedule-dialog-alert", err.message);
  } finally {
    submitBtn.disabled = false;
  }
});

// --- Backup & Restore Dialog ---
document.getElementById("btn-open-backup").addEventListener("click", () => {
  setDialogAlert("backup-dialog-alert", "");
  document.getElementById("backup-import-form").reset();
  openModal("backup-dialog");
});

document.getElementById("btn-export-backup").addEventListener("click", async () => {
  setDialogAlert("backup-dialog-alert", "");
  const btn = document.getElementById("btn-export-backup");
  btn.disabled = true;
  try {
    const data = await apiFetch("/backup/export");
    const blob = new Blob([JSON.stringify(data, null, 2) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const stamp = new Date().toISOString().slice(0, 10);
    const link = el("a", { href: url, download: `dieengs-backup-${stamp}.json` });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showBanner("Downloaded DieEngs backup JSON.", "ok");
  } catch (err) {
    setDialogAlert("backup-dialog-alert", err.message);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("backup-import-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  setDialogAlert("backup-dialog-alert", "");
  const form = e.currentTarget;
  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }
  const fileInput = document.getElementById("backup-file-input");
  const file = fileInput.files && fileInput.files[0];
  if (!file) {
    setDialogAlert("backup-dialog-alert", "Select a backup JSON file first.");
    return;
  }
  if (file.size > 2 * 1024 * 1024) {
    setDialogAlert("backup-dialog-alert", "Backup file exceeds the 2 MB limit.");
    return;
  }
  const btn = document.getElementById("btn-import-backup");
  btn.disabled = true;
  btn.textContent = "Restoring…";
  try {
    const rawText = await file.text();
    let parsed;
    try {
      parsed = JSON.parse(rawText);
    } catch {
      throw new Error("Selected file is not valid JSON.");
    }
    if (!parsed || typeof parsed !== "object") {
      throw new Error("Backup file must contain a JSON object.");
    }
    const payload = {
      schema_version: parsed.schema_version || 1,
      replace: document.getElementById("backup-replace-mode").checked,
      devices: parsed.devices || {},
      webhooks: parsed.webhooks || {},
      scenes: parsed.scenes || {},
      schedules: parsed.schedules || {},
      custom_drivers: Array.isArray(parsed.custom_drivers) ? parsed.custom_drivers : [],
    };
    const res = await apiFetch("/backup/import", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    document.getElementById("backup-dialog").close();
    await hub.loadCoreData();
    const macToName = new Map(
      Object.entries(state.devices).map(([dName, entry]) => [entry.mac.toUpperCase(), dName])
    );
    for (const dev of state.scannedDevices) {
      dev.fingerprint.already_registered = macToName.get(dev.mac.toUpperCase()) || null;
    }
    hub.renderScanResults();
    const imp = res.imported || {};
    showBanner(
      `Restored ${plural(imp.devices || 0, "device")}, ${plural(imp.custom_drivers || 0, "custom profile")}, ${plural(imp.scenes || 0, "scene")}, and ${plural(imp.schedules || 0, "schedule")}.`,
      "ok"
    );
  } catch (err) {
    setDialogAlert("backup-dialog-alert", err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Restore backup";
  }
});

export { renderAutomations };
