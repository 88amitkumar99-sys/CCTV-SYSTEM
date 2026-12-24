"use strict";
/* Camera Setup page: camera list, Camera Config, Recording Config, Telegram and Google Drive windows. */

let cfg = null;          // /api/config
let cameras = [];
window.__camEditing = () => !!editId;   // Close applies the changes only when an existing camera is edited
let editId = null;       // camera being edited in the open window (null = new camera)
let editHasPassword = false;
let listSig = "";

/* ======================================================= camera list */
function hideSecret(url) {
  return String(url || "").replace(/(\/\/[^:@\/]+):[^@\/]*@/, "$1:***@");
}

function stateChip(c) {
  const s = c.status || {};
  if (!c.enabled || s.state === "off") return '<span class="chip off">Off</span>';
  if (s.state === "scheduled") return '<span class="chip warn">Scheduled</span>';
  if (s.state === "recording") return '<span class="chip ok">Recording</span>';
  if (s.state === "offline") return '<span class="chip bad">Offline</span>';
  return '<span class="chip warn">Connecting</span>';
}

function renderCameras() {
  const box = $("#camList");
  if (!cameras.length) {
    box.innerHTML = '<div class="empty panel">No cameras yet. Press <b>Add Camera</b> to add your first one.</div>';
    return;
  }
  box.innerHTML = cameras.map((c) => {
    const where = c.source === "onvif"
      ? `ONVIF &middot; ${esc(c.onvif.host)}${c.onvif.port ? ":" + esc(c.onvif.port) : ""}`
      : `RTSP &middot; ${esc(hideSecret(c.rtsp_url))}`;
    const err = c.enabled && c.status && c.status.state === "offline" && c.status.error
      ? `<div class="meta">${esc(c.status.error)}</div>` : "";
    const mic = c.audio === false ? '<span class="chip bad">Mic off</span>' : '<span class="chip ok">Mic on</span>';
    const sc = c.schedule && c.schedule.enabled
      ? `<span class="chip warn" title="Records only in this time window">Schedule ${esc(c.schedule.start)}-${esc(c.schedule.end)}</span>` : "";
    return `<div class="cam" data-id="${esc(c.id)}">
      <div class="info">
        <div class="name">${esc(c.name)}<span class="chips">${stateChip(c)}${sc}${mic}</span></div>
        <div class="meta">${where}</div>${err}
      </div>
      <div class="actions">
        <label class="switch" title="${c.enabled ? "Turn camera off" : "Turn camera on"}">
          <input type="checkbox" data-act="toggle" ${c.enabled ? "checked" : ""} aria-label="Camera on/off">
          <span class="track"></span>
        </label>
        <button class="btn small" type="button" data-act="edit">Edit</button>
        <button class="btn small danger" type="button" data-act="delete">Delete</button>
      </div>
    </div>`;
  }).join("");
}

async function loadCameras(force) {
  try {
    const d = await api("GET", "/api/cameras");
    const sig = JSON.stringify(d.cameras);
    cameras = d.cameras;
    if (force || sig !== listSig) {
      listSig = sig;
      renderCameras();
    }
  } catch (e) { /* keep the last list; the next poll will retry */ }
}

$("#camList").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-act]");
  if (!btn || btn.dataset.act === "toggle") return;
  const id = btn.closest(".cam").dataset.id;
  const cam = cameras.find((c) => c.id === id);
  if (!cam) return;
  if (btn.dataset.act === "edit") {
    openCameraWindow(cam);
  } else if (btn.dataset.act === "delete") {
    if (!(await askConfirm("Delete camera?", `"${cam.name}" and its settings will be removed. Recordings that are already saved stay where they are.`, "Delete"))) return;
    try {
      await api("DELETE", "/api/cameras/" + id);
      toast("Camera deleted", "ok");
    } catch (err) { toast(err.message, "bad"); }
    loadCameras(true);
  }
});

$("#camList").addEventListener("change", async (e) => {
  const sw = e.target.closest('[data-act="toggle"]');
  if (!sw) return;
  const id = sw.closest(".cam").dataset.id;
  const enabled = sw.checked;
  sw.disabled = true;
  try {
    await api("POST", `/api/cameras/${id}/toggle`, { enabled });
    toast(enabled ? "Camera turned on" : "Camera turned off", "ok");
  } catch (err) {
    sw.checked = !enabled;
    toast(err.message, "bad");
  }
  sw.disabled = false;
  loadCameras(true);
});

/* ======================================================= window 1: add / edit */
function openCameraWindow(cam) {
  editId = cam ? cam.id : null;
  editHasPassword = !!(cam && cam.onvif && cam.onvif.has_password);
  $("#winTitle").textContent = cam ? "Edit Camera" : "Add Camera";
  $("#camCfgSummary").textContent = cam
    ? `${cam.name} · ${cam.source.toUpperCase()}`
    : "Camera name and feed source (RTSP or ONVIF)";
  fillCameraForm(cam);
  refreshRecSummary();
  openWin("winCamera");
}

$("#addCam").addEventListener("click", () => openCameraWindow(null));
$("#winCamera").addEventListener("closed", () => loadCameras(true));
$("#openCamCfg").addEventListener("click", () => { stopPreview(); showMsg($("#testMsg"), ""); openWin("winCamCfg"); });
$("#openRecCfg").addEventListener("click", openRecordingWindow);

/* ======================================================= window 2: camera config */
function currentSource() { return radioValue("src"); }

function showSourcePane() {
  const onvif = currentSource() === "onvif";
  $("#srcTog").checked = onvif;
  $("#srcL").classList.toggle("on", !onvif); $("#srcR").classList.toggle("on", onvif);
  $("#paneRtsp").classList.toggle("hidden", onvif);
  $("#paneOnvif").classList.toggle("hidden", !onvif);
  stopPreview();
  showMsg($("#testMsg"), "");
}
$$('input[name="src"]').forEach((r) => r.addEventListener("change", showSourcePane));
$("#srcTog").addEventListener("change", () => {
  document.querySelector(`input[name="src"][value="${$("#srcTog").checked ? "onvif" : "rtsp"}"]`).checked = true;
  showSourcePane();
});

/* schedule recording */
const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
function clock12(v) {
  const [h, m] = (v || "00:00").split(":").map(Number);
  return `${((h + 11) % 12) + 1}:${String(m).padStart(2, "0")} ${h < 12 ? "AM" : "PM"}`;
}
function schedSummary() {
  const days = $$("#schDays input").filter((c) => c.checked).map((c) => +c.value);
  const s = $("#schStart").value || "00:00", e = $("#schEnd").value || "23:59";
  let d = days.length === 7 ? "every day" : days.length === 0 ? "no day selected"
    : days.join(",") === "0,1,2,3,4" ? "Mon to Fri" : days.join(",") === "5,6" ? "Sat and Sun"
    : days.map((x) => DAY_NAMES[x]).join(", ");
  const over = e < s ? " (ends the next day)" : "";
  $("#schSum").textContent = days.length ? `Records ${d}, from ${clock12(s)} until ${clock12(e)}${over}.` : "Pick at least one day.";
  $("#schSum").classList.toggle("bad", !days.length);
}
$$("#schDays input, #schStart, #schEnd").forEach((x) => x.addEventListener("change", schedSummary));
$$("[data-preset]").forEach((b) => b.addEventListener("click", () => {
  const set = { all: [0, 1, 2, 3, 4, 5, 6], week: [0, 1, 2, 3, 4], end: [5, 6] }[b.dataset.preset];
  $$("#schDays input").forEach((c) => { c.checked = set.includes(+c.value); });
  schedSummary();
}));

function showSchedule() {
  schedSummary();
  const on = $("#schOn").checked;
  $("#schReveal").classList.toggle("closed", !on);
  const el = $("#schState"); el.textContent = on ? "On" : "Off"; el.className = "mic-state " + (on ? "on" : "off");
}
$("#schOn").addEventListener("change", showSchedule);
function fillSchedule(sc) {
  sc = sc || {};
  $("#schOn").checked = !!sc.enabled;
  const days = sc.days || [0, 1, 2, 3, 4, 5, 6];
  $$("#schDays input").forEach((c) => { c.checked = days.includes(+c.value); });
  $("#schStart").value = sc.start || "08:00";
  $("#schEnd").value = sc.end || "20:00";
  showSchedule();
}
function schedulePayload() {
  return { enabled: $("#schOn").checked, days: $$("#schDays input").filter((c) => c.checked).map((c) => +c.value),
           start: $("#schStart").value || "00:00", end: $("#schEnd").value || "23:59" };
}

function showMicState() {
  const on = $("#cAudio").checked;
  const el = $("#micState");
  el.textContent = on ? "On" : "Off";
  el.className = "mic-state " + (on ? "on" : "off");
}
$("#cAudio").addEventListener("change", showMicState);

function fillCameraForm(cam) {
  $("#cName").value = cam ? cam.name : "";
  $("#cAudio").checked = cam ? cam.audio !== false : true;
  showMicState();
  setRadio("src", cam ? cam.source : "rtsp");
  showSourcePane();
  $("#cRtsp").value = cam && cam.source === "rtsp" ? cam.rtsp_url : "";
  const o = (cam && cam.onvif) || {};
  $("#oHost").value = o.host || "";
  $("#oPort").value = o.port || "";
  $("#oUser").value = o.username || "";
  $("#oPass").value = "";
  $("#oPass").placeholder = editHasPassword ? "Saved - leave empty to keep" : "";
  $("#onvHostBox").classList.toggle("hidden", !o.host);
  $("#onvCred").classList.toggle("hidden", !o.host);     // username / password appear after a search or "Enter IP address"
  $("#onvFound").classList.add("hidden");
  $("#onvFound").innerHTML = "";
  setProfiles(o.profile_token ? [{ token: o.profile_token, name: "Saved profile", width: 0, height: 0, encoding: "" }] : [],
              o.profile_token || "");
  showMsg($("#cfgErr"), "");
  showMsg($("#testMsg"), "");
  stopPreview();
  showSourcePane();
}

function setProfiles(profiles, chosen) {
  const sel = $("#oProfile");
  sel.innerHTML = profiles.map((p) => {
    const size = p.width ? ` - ${p.width}x${p.height}` : "";
    return `<option value="${esc(p.token)}">${esc(p.name || p.token)}${size} ${esc(p.encoding || "")}</option>`;
  }).join("");
  if (chosen) sel.value = chosen;
  $("#onvProfileBox").classList.toggle("hidden", profiles.length < 2);
}

function stopPreview() {
  $("#testPreview").innerHTML = "<span>Live preview appears here</span>";
}
$("#winCamCfg").addEventListener("closed", stopPreview);

function cameraPayload() {
  const src = currentSource();
  const p = { name: $("#cName").value.trim(), source: src, audio: $("#cAudio").checked };
  if (src === "rtsp") {
    p.rtsp_url = $("#cRtsp").value.trim();
  } else {
    p.onvif = {
      host: $("#oHost").value.trim(),
      port: $("#oPort").value.trim(),
      username: $("#oUser").value.trim(),
      password: $("#oPass").value,
      profile_token: $("#oProfile").value || "",
    };
  }
  return p;
}

/* -- ONVIF search / manual IP -- */
$("#onvManual").addEventListener("click", () => {
  $("#onvHostBox").classList.remove("hidden");
  $("#onvCred").classList.remove("hidden");
  $("#oHost").focus();
});

$("#onvSearch").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const box = $("#onvFound");
  busy(btn, true, "Searching...");
  box.classList.remove("hidden");
  box.innerHTML = '<div class="hint">Looking for ONVIF cameras (takes a few seconds)&hellip;</div>';
  try {
    const d = await api("GET", "/api/onvif/discover");
    if (!d.cameras.length) {
      box.innerHTML = '<div class="hint">No ONVIF cameras found. Use "Enter IP address manually" instead.</div>';
    } else {
      box.innerHTML = d.cameras.map((c) => `<button type="button" data-ip="${esc(c.ip)}" data-port="${esc(c.port)}">
        <span>${esc(c.name || c.hardware || "ONVIF camera")}</span><span class="muted mono">${esc(c.ip)}:${esc(c.port)}</span></button>`).join("");
      $("#onvCred").classList.remove("hidden");           // user name / password only once a camera was found
    }
  } catch (err) {
    box.innerHTML = `<div class="msg bad">${esc(err.message)}</div>`;
  }
  busy(btn, false);
});

$("#onvFound").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ip]");
  if (!b) return;
  $$("#onvFound button").forEach((x) => x.classList.remove("sel"));
  b.classList.add("sel");
  $("#oHost").value = b.dataset.ip;
  $("#oPort").value = b.dataset.port;
  $("#onvHostBox").classList.remove("hidden");
  $("#onvCred").classList.remove("hidden");
  $("#oUser").focus();
});

/* -- test + live preview -- */
$("#btnTest").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const p = cameraPayload();
  const body = { source: p.source, rtsp_url: p.rtsp_url, onvif: p.onvif, camera_id: editId };
  stopPreview();
  busy(btn, true, "Testing...");
  showMsg($("#testMsg"), "Connecting to the camera…", "");
  try {
    const d = await api("POST", "/api/camera/test", body);
    if (d.profiles) setProfiles(d.profiles, d.profile_token);
    showMsg($("#testMsg"), `Camera works. Video: ${d.video}. Audio: ${d.audio}.`, "ok");
    const img = new Image();
    img.alt = "Live camera preview";
    img.src = "/api/preview/" + d.token;
    $("#testPreview").innerHTML = "";
    $("#testPreview").appendChild(img);
  } catch (err) {
    if (err.data && err.data.profiles) setProfiles(err.data.profiles, err.data.profile_token);
    showMsg($("#testMsg"), "Test failed: " + err.message, "bad");
  }
  busy(btn, false);
});

/* -- save (always available, even if the test failed) -- */
$("#btnSaveCam").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const p = cameraPayload();
  if (editId && p.source === "onvif" && !p.onvif.password && editHasPassword) p.onvif.password = "";
  busy(btn, true, "Saving...");
  showMsg($("#cfgErr"), "");
  try {
    if (editId) {
      await api("PUT", "/api/cameras/" + editId, p);
    } else {
      const d = await api("POST", "/api/cameras", p);
      editId = d.camera.id;
      $("#winTitle").textContent = "Edit Camera";
    }
    editHasPassword = p.source === "onvif" && (!!p.onvif.password || editHasPassword);
    $("#camCfgSummary").textContent = `${p.name} · ${p.source.toUpperCase()}`;
    toast("Camera saved", "ok");
    closeWin("winCamCfg");
    loadCameras(true);
  } catch (err) {
    showMsg($("#cfgErr"), err.message, "bad");
  }
  busy(btn, false);
});

/* ======================================================= window 3: recording config */
async function loadConfig() {
  cfg = await api("GET", "/api/config");
  return cfg;
}

function durationText(r) {
  const m = r.duration_mode === "custom" ? r.duration_custom_min : r.duration_mode;
  return `${m} min files`;
}

function refreshRecSummary() {
  if (!cfg) return;
  const r = cfg.recording;
  let dest;
  if (r.save_mode === "usb") {
    dest = r.usb_path_mode === "custom" && r.usb_custom_path ? "USB " + r.usb_custom_path : "USB";
  } else {
    dest = r.cloud_provider === "gdrive" ? "Google Drive" : "Telegram";
  }
  $("#recSummary").textContent = `${durationText(r)} · ${dest}`;
}

function telegramReady() { return cfg && cfg.telegram.has_token && !!cfg.telegram.chat_id; }

function refreshChips() {
  const tgOk = telegramReady();
  setChip($("#alertChip"), tgOk, "Configured", "Not configured");
  const prov = radioValue("cloud");
  const gd = prov === "gdrive";
  const ok = gd ? cfg.gdrive.connected : tgOk;
  setChip($("#cloudChip"), ok, gd ? "Connected" : "Configured", gd ? "Not connected" : "Not configured");
  $("#cloudSvcName").textContent = gd ? "Google Drive" : "Telegram";
  $("#btnCloudCfg").textContent = gd ? "Google Drive details" : "Telegram details";
}

function setChip(el, ok, yes, no) {
  el.className = "chip " + (ok ? "ok" : "bad");           // green when ready, red when something is missing
  el.textContent = ok ? yes : no;
}

/* "Recordings are saved to ..." follows what is selected / typed right now */
function updateUsbPath() {
  const custom = radioValue("usbpath") === "custom";
  const typed = $("#usbCustom").value.trim();
  const el = $("#usbPathShown");
  if (custom) {
    el.textContent = typed || "Type a folder path above";
    el.classList.toggle("placeholder", !typed);
  } else {
    el.textContent = cfg ? cfg.defaults.usb_default_path : "";
    el.classList.remove("placeholder");
  }
}

function syncToggles() {
  const cloud = radioValue("save") !== "usb";
  $("#saveTog").checked = cloud;
  $("#svR").classList.toggle("on", cloud); $("#svL").classList.toggle("on", !cloud);
  const u = $("#recTo").checked;
  $("#rtR").classList.toggle("on", u); $("#rtL").classList.toggle("on", !u);
  $("#ramReveal").classList.toggle("closed", u);
  $("#recToHint").textContent = u
    ? "Live recording is written straight to the USB drive first, then uploaded. Best for large files over 500 MB (up to 2 GB). If the USB drive is missing, RAM is used."
    : "Live recording is written to RAM (fast, no wear on the drive). Best for normal files under 500 MB.";
}
$("#saveTog").addEventListener("change", () => {
  const r = document.querySelector(`input[name="save"][value="${$("#saveTog").checked ? "cloud" : "usb"}"]`);
  r.checked = true; updateRecPanes();
});
$("#recTo").addEventListener("change", updateRecPanes);

/* RAM size: saved to the device, used after the next restart of CCTV-SYSTEM */
const mbText = (x) => x >= 1024 ? `${(x / 1024).toFixed(x % 1024 ? 1 : 0).replace(/\.0$/, "")} GB` : `${x} MB`;
let ramSys = null;
function renderRam(note) {
  const s = ramSys; if (!s) return;
  const x = +$("#ramRange").value;
  $("#ramVal").textContent = mbText(x);
  $("#ramCur").textContent = mbText(s.current_mb) + (s.pending ? ` (after restart: ${mbText(s.configured_mb)})` : "");
  const n = $("#ramNote");
  n.classList.toggle("warn", x > 2048 || !!s.ram_error);
  n.textContent = note || (s.pending && (s.ram_error || (s.helper_log ? "Not applied yet. Helper log: " + s.helper_log : "")) ? (s.ram_error || "Not applied yet. Helper log: " + s.helper_log) : null) || (x > 2048
    ? "Large size: make sure this device has enough free memory left for the system, or it may become unstable."
    : (x === s.configured_mb ? "Change the slider to set a new size." : `New size ${mbText(x)} will be used after the next restart.`));
}
$("#ramRange").addEventListener("input", () => renderRam());
/* mouse wheel over the slider changes the size (64 MB per notch, 256 MB with Shift) */
$("#ramRange").addEventListener("wheel", (e) => {
  e.preventDefault();
  const r = e.currentTarget, step = e.shiftKey ? 256 : 64;
  const dir = (e.deltaY || e.deltaX) < 0 ? 1 : -1;
  r.value = Math.max(+r.min, Math.min(+r.max, +r.value + dir * step));
  renderRam();
}, { passive: false });
$("#ramSave").addEventListener("click", async (e) => {
  const btn = e.currentTarget, mb = +$("#ramRange").value;
  busy(btn, true, "Saving...");
  try {
    const d = await api("PUT", "/api/system/ram", { mb });
    ramSys = d.system;
    renderRam();
    if (ramSys.pending) { $("#ramNew").textContent = mbText(mb); $("#ramAsk").classList.remove("hidden"); }
    else $("#ramAsk").classList.add("hidden");
  } catch (err) { toast(err.message, "bad"); }
  busy(btn, false);
});
$("#ramLater").addEventListener("click", () => {
  $("#ramAsk").classList.add("hidden");
  renderRam(`Saved. ${mbText(ramSys.configured_mb)} will be used after the next restart.`);
});
$("#ramNow").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Restarting...");
  try {
    await api("POST", "/api/system/restart", {});
    $("#ramAsk").classList.add("hidden");
    renderRam("Restarting CCTV-SYSTEM... you go to the home page when it is back (about 20 seconds).");
    toast("CCTV-SYSTEM is restarting", "warn");
    // only the container restarts, not the device: wait until the panel answers again, then reload
    let down = false;
    for (let i = 0; i < 60; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      try { const r = await fetch("/api/auth/ping", { method: "POST" }); if (down && r.status < 500) return location.href = "/"; }
      catch (_) { down = true; }
      if (i > 8 && !down) return location.href = "/";       // restart finished faster than our polling
    }
  } catch (err) { toast(err.message, "bad"); }
  busy(btn, false);
});

/* ---- Telegram account login for big files (same login as the Download Recording page) */
let acct = { step: "", loggedIn: false };
function acMsg(t, kind) { showMsg($("#acMsg"), t, kind || ""); }
function renderAcct() {
  const on = $("#tgLarge").checked && radioValue("cloud") === "telegram";
  $("#acctRowChip").textContent = acct.loggedIn ? "Signed in" : "Not signed in";
  $("#acctRowChip").className = "chip " + (acct.loggedIn ? "ok" : "bad");
  $("#acctChip").textContent = acct.loggedIn ? "Signed in" : "Not signed in";
  $("#acctChip").className = "chip " + (acct.loggedIn ? "ok" : "bad");
  $("#acctOut").classList.toggle("hidden", !acct.loggedIn);
  $("#acctForm").classList.toggle("hidden", acct.loggedIn);
  $("#acCodeBox").classList.toggle("hidden", acct.step !== "code");
  $("#acPassBox").classList.toggle("hidden", acct.step !== "password");
  $("#acVerifyRow").classList.toggle("hidden", !acct.step);
}
async function loadAcct() {
  try {
    const [st, se] = await Promise.all([api("GET", "/api/dl/status"), api("GET", "/api/dl/settings")]);
    acct.loggedIn = !!st.logged_in;
    if (st.telethon_error) acMsg(st.telethon_error, "bad");
    const s = se.settings || {};
    if (!$("#acId").value) $("#acId").value = s.api_id || "";
    if (!$("#acPhone").value) $("#acPhone").value = s.phone || "";
    if (!$("#acTarget").value) $("#acTarget").value = s.chat_target || "";
    $("#acHash").placeholder = s.has_api_hash ? `saved (${s.api_hash_hint}) - leave empty to keep` : "paste once";
  } catch (e) { acMsg(e.message, "bad"); }
  renderAcct();
}
$("#acTarget").addEventListener("change", async () => {
  try { await api("PUT", "/api/dl/settings", { chat_target: $("#acTarget").value.trim() }); toast("Saved", "ok"); }
  catch (e) { acMsg(e.message, "bad"); }
});
$("#acSend").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Sending...");
  try {
    const body = { api_id: $("#acId").value.trim(), phone: $("#acPhone").value.trim(), chat_target: $("#acTarget").value.trim() };
    if ($("#acHash").value.trim()) body.api_hash = $("#acHash").value.trim();
    await api("PUT", "/api/dl/settings", body);
    const d = await api("POST", "/api/dl/login/send", {});
    if (d.state === "already") { acct.loggedIn = true; acMsg("Signed in.", "ok"); }
    else { acct.step = "code"; acMsg("The login code was sent to your Telegram app.", "ok"); }
  } catch (err) { acMsg(err.message, "bad"); }
  busy(btn, false);
  renderAcct();
});
$("#acVerify").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Checking...");
  try {
    const d = await api("POST", "/api/dl/login/verify", { otp: $("#acOtp").value.trim(), password: $("#acPwd").value });
    if (d.state === "need_password") { acct.step = "password"; acMsg("Telegram needs your two-step verification password.", "warn"); }
    else { acct.step = ""; acct.loggedIn = true; $("#acOtp").value = ""; $("#acPwd").value = ""; acMsg("", ""); toast("Telegram account signed in", "ok"); }
  } catch (err) { acMsg(err.message, "bad"); }
  busy(btn, false);
  renderAcct();
});
$("#acctOut").addEventListener("click", async () => {
  try { await api("POST", "/api/dl/logout"); acct = { step: "", loggedIn: false }; toast("Signed out of Telegram", "ok"); }
  catch (e) { acMsg(e.message, "bad"); }
  renderAcct();
});

function showTgLarge() {
  if (!cfg) return;
  const on = $("#tgLarge").checked, tg = radioValue("cloud") === "telegram";
  $("#tmL").classList.toggle("on", !on); $("#tmR").classList.toggle("on", on);
  $("#tgModeRow").classList.toggle("hidden", !tg);
  $("#svcReveal").classList.toggle("closed", tg && on);       // bot details only in Bot mode
  $("#acctReveal").classList.toggle("closed", !(tg && on));   // account details only in My account mode
  $("#tgModeHint").textContent = on
    ? "All files are sent with your own Telegram account (up to 2 GB). No bot is needed for recordings."
    : "Files are sent by your Telegram bot. Telegram allows up to 50 MB per file, so longer recordings are split.";
  renderAcct();
  const big = on && tg;
  $("#splitHint").textContent = big
    ? "My account is on: parts are up to 1.9 GB."
    : "Telegram does not accept files above 50 MB, so larger recordings are split into parts.";
  $("#splitDefaultLabel").textContent = big ? "Up to 1.9 GB (my account)" : `${cfg.defaults.split_mb} MB (default)`;
}
$("#tgLarge").addEventListener("change", () => { showTgLarge(); if ($("#tgLarge").checked) loadAcct(); });
$("#btnAcctCfg").addEventListener("click", () => { openWin("winTgAcct"); loadAcct(); });

/* ---- USB: auto delete old recordings */
function ucSummary() {
  const on = $("#ucOn").checked;
  $("#ucReveal").classList.toggle("closed", !on);
  const el = $("#ucState"); el.textContent = on ? "On" : "Off"; el.className = "mic-state " + (on ? "on" : "off");
  const d = +$("#ucDays").value || 30, p = +$("#ucPct").value || 0;
  $("#ucSum").textContent = `Recordings older than ${d} day${d === 1 ? "" : "s"} are deleted from the USB drive` +
    (p ? `, and the oldest ones too whenever the drive is more than ${p}% full.` : ".");
}
$$("#ucOn, #ucDays, #ucPct").forEach((x) => x.addEventListener("input", ucSummary));
function fillUsbCleanup(u) {
  u = u || {};
  $("#ucOn").checked = !!u.enabled; $("#ucDays").value = u.days || 30; $("#ucPct").value = u.max_percent || 0;
  ucSummary();
}
function usbCleanupPayload() {
  return { enabled: $("#ucOn").checked, days: $("#ucDays").value === "" ? 30 : +$("#ucDays").value, max_percent: +$("#ucPct").value || 0 };
}

function updateRecPanes() {
  $("#durReveal").classList.toggle("closed", radioValue("dur") !== "custom");
  $("#splitReveal").classList.toggle("closed", radioValue("split") !== "custom");
  syncToggles();
  const usb = radioValue("save") === "usb";
  $("#usbReveal").classList.toggle("closed", !usb);
  $("#cloudReveal").classList.toggle("closed", usb);
  showTgLarge();
  $("#usbCustomBox").classList.toggle("hidden", radioValue("usbpath") !== "custom");
  const comp = $("#rCompress").checked;
  $("#compReveal").classList.toggle("closed", !comp);
  const cs = $("#compState"); cs.textContent = comp ? "On" : "Off"; cs.classList.toggle("on", comp);
  updateUsbPath();
  if (cfg) refreshChips();
}
["dur", "split", "save", "usbpath", "cloud"].forEach((n) =>
  $$(`input[name="${n}"]`).forEach((r) => r.addEventListener("change", updateRecPanes)));
$("#usbCustom").addEventListener("input", updateUsbPath);
$("#rCompress").addEventListener("change", updateRecPanes);
$$('input[name="clevel"]').forEach((r) => r.addEventListener("change", updateRecPanes));

async function openRecordingWindow() {
  try {
    await loadConfig();
  } catch (e) { toast(e.message, "bad"); return; }
  const r = cfg.recording;
  setRadio("dur", r.duration_mode);
  $("#durCustom").value = r.duration_mode === "custom" ? r.duration_custom_min : 0;
  setRadio("split", r.split_mode);
  $("#splitCustom").value = r.split_mode === "custom" ? r.split_custom_mb : 0;
  $("#splitDefaultLabel").textContent = `${cfg.defaults.split_mb} MB (default)`;
  setRadio("save", r.save_mode);
  setRadio("usbpath", r.usb_path_mode);
  $("#usbCustom").value = r.usb_custom_path || "";
  setRadio("cloud", r.cloud_provider);
  $("#recTo").checked = r.record_to === "usb";
  $("#tgLarge").checked = !!r.telegram_large;
  fillUsbCleanup(r.usb_cleanup);
  fillSchedule(r.schedule);
  acct.step = "";
  showTgLarge();
  if (r.telegram_large) loadAcct();
  ramSys = cfg.system;
  $("#ramRange").min = ramSys.min; $("#ramRange").max = ramSys.max;
  $("#ramRange").value = ramSys.configured_mb;
  $("#ramAsk").classList.add("hidden");
  renderRam();
  $("#rCompress").checked = !!r.compress;
  setRadio("clevel", r.compress_level || "light");
  showMsg($("#recErr"), "");
  updateRecPanes();
  openWin("winRecCfg");
}

$("#btnSaveRec").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const body = {
    duration_mode: radioValue("dur"),
    duration_custom_min: $("#durCustom").value,
    split_mode: radioValue("split"),
    split_custom_mb: $("#splitCustom").value,
    save_mode: radioValue("save"),
    usb_path_mode: radioValue("usbpath"),
    usb_custom_path: $("#usbCustom").value,
    cloud_provider: radioValue("cloud"),
    record_to: $("#recTo").checked ? "usb" : "ram",
    telegram_large: $("#tgLarge").checked,
    schedule: schedulePayload(),
    usb_cleanup: usbCleanupPayload(),
    compress: $("#rCompress").checked,
    compress_level: radioValue("clevel"),
  };
  busy(btn, true, "Saving...");
  showMsg($("#recErr"), "");
  try {
    const d = await api("PUT", "/api/recording", body);
    await loadConfig();
    refreshRecSummary();
    toast("Recording settings saved", "ok");
    if (body.save_mode === "usb" && !d.usb_present) toast("USB drive not found right now. Files stay in RAM until it is available.", "warn");
    if (body.save_mode === "cloud" && body.cloud_provider === "telegram" && !telegramReady()) toast("Telegram details are still missing.", "warn");
    if (body.save_mode === "cloud" && body.cloud_provider === "gdrive" && !cfg.gdrive.connected) toast("Google Drive is not connected yet.", "warn");
    closeWin("winRecCfg");
  } catch (err) {
    showMsg($("#recErr"), err.message, "bad");
  }
  busy(btn, false);
});

$("#btnAlertCfg").addEventListener("click", openTelegramWindow);
$("#btnCloudCfg").addEventListener("click", () => {
  if (radioValue("cloud") === "gdrive") openGdriveWindow(); else openTelegramWindow();
});

/* ======================================================= window 4: Telegram */
function openTelegramWindow() {
  const t = cfg.telegram;
  $("#tgName").value = t.bot_name || "";
  $("#tgToken").value = "";
  $("#tgToken").placeholder = t.has_token ? `Saved (${t.token_hint}) - leave empty to keep` : "123456789:AAExampleTokenFromBotFather";
  $("#tgChat").value = t.chat_id || "";
  showMsg($("#tgMsg"), "");
  openWin("winTelegram");
}

function tgBody() {
  return { bot_name: $("#tgName").value.trim(), bot_token: $("#tgToken").value.trim(), chat_id: $("#tgChat").value.trim() };
}

$("#tgDetect").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Detecting...");
  try {
    const d = await api("POST", "/api/telegram/detect", tgBody());
    $("#tgChat").value = d.chat_id;
    showMsg($("#tgMsg"), `Chat found${d.name ? ": " + d.name : ""}.`, "ok");
  } catch (err) { showMsg($("#tgMsg"), err.message, "bad"); }
  busy(btn, false);
});

$("#tgTest").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Sending...");
  try {
    await api("POST", "/api/telegram/test", tgBody());
    showMsg($("#tgMsg"), "Test message sent. Check Telegram.", "ok");
  } catch (err) { showMsg($("#tgMsg"), err.message, "bad"); }
  busy(btn, false);
});

$("#tgSave").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Saving...");
  try {
    const d = await api("PUT", "/api/telegram", tgBody());
    await loadConfig();
    if ($("#winRecCfg").classList.contains("open")) refreshChips();
    if (d.warning) toast(d.warning, "warn"); else toast("Telegram saved", "ok");
    closeWin("winTelegram");
  } catch (err) { showMsg($("#tgMsg"), err.message, "bad"); }
  busy(btn, false);
});

/* ======================================================= window 5: Google Drive */
let gdTimer = null;

function stopGdPoll() { if (gdTimer) { clearInterval(gdTimer); gdTimer = null; } }
$("#winGdrive").addEventListener("closed", stopGdPoll);

function renderGdState() {
  const ok = cfg.gdrive.connected;
  $("#gdChip").className = "chip " + (ok ? "ok" : "bad");
  $("#gdChip").textContent = ok ? "Connected" : "Not connected";
  $("#gdConnect").textContent = ok ? "Reconnect" : "Connect Google Drive";
  $("#gdDisconnect").classList.toggle("hidden", !ok);
}

function openGdriveWindow() {
  const g = cfg.gdrive;
  $("#gdId").value = g.client_id || "";
  $("#gdSecret").value = "";
  $("#gdSecret").placeholder = g.has_secret ? `Saved (${g.secret_hint}) - leave empty to keep` : "";
  $("#gdFolder").value = g.folder_name || "CCTV-SYSTEM";
  $("#gdPerCam").checked = g.per_camera_folders !== false;
  $("#gdFlow").classList.add("hidden");
  showMsg($("#gdMsg"), "");
  renderGdState();
  openWin("winGdrive");
}

function gdBody() {
  return { client_id: $("#gdId").value.trim(), client_secret: $("#gdSecret").value.trim(),
           folder_name: $("#gdFolder").value.trim(), per_camera_folders: $("#gdPerCam").checked };
}

async function saveGdrive() {
  await api("PUT", "/api/gdrive", gdBody());
  $("#gdSecret").value = "";
  await loadConfig();
  renderGdState();
}

$("#gdConnect").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Starting...");
  showMsg($("#gdMsg"), "");
  try {
    await saveGdrive();
    const d = await api("POST", "/api/gdrive/auth/start");
    const f = d.flow;
    $("#gdLink").textContent = f.verification_url;
    $("#gdLink").href = f.verification_url;
    $("#gdCode").textContent = f.user_code;
    $("#gdFlow").classList.remove("hidden");
    stopGdPoll();
    gdTimer = setInterval(pollGdrive, 3000);
  } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); }
  busy(btn, false);
});

async function pollGdrive() {
  try {
    const d = await api("GET", "/api/gdrive/auth/status");
    if (d.connected) {
      stopGdPoll();
      $("#gdFlow").classList.add("hidden");
      await loadConfig();
      renderGdState();
      showMsg($("#gdMsg"), "Google Drive is connected.", "ok");
      if ($("#winRecCfg").classList.contains("open")) refreshChips();
    } else if (d.flow && d.flow.status === "error") {
      stopGdPoll();
      $("#gdFlow").classList.add("hidden");
      showMsg($("#gdMsg"), d.flow.message || "Authorisation failed", "bad");
    }
  } catch (err) { /* transient, try again */ }
}

$("#gdTest").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Testing...");
  try {
    await api("POST", "/api/gdrive/test");
    showMsg($("#gdMsg"), "Google Drive connection works.", "ok");
  } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); }
  busy(btn, false);
});

$("#gdDisconnect").addEventListener("click", async () => {
  if (!(await askConfirm("Disconnect Google Drive?", "Uploads stop until you connect again.", "Disconnect"))) return;
  try {
    await api("POST", "/api/gdrive/disconnect");
    await loadConfig();
    renderGdState();
    showMsg($("#gdMsg"), "Disconnected.", "ok");
  } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); }
});

$("#gdSave").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  busy(btn, true, "Saving...");
  try {
    await saveGdrive();
    if ($("#winRecCfg").classList.contains("open")) refreshChips();
    toast("Google Drive settings saved", "ok");
    closeWin("winGdrive");
  } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); }
  busy(btn, false);
});

/* ======================================================= start */
loadConfig().then(refreshRecSummary).catch(() => {});
loadCameras(true);
setInterval(() => { if (!document.hidden) loadCameras(false); }, 4000);


/* every block that opens (a hidden part becomes visible) slides open smoothly */
(function () {
  if (window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  new MutationObserver((list) => {
    // a swap (one block hides while another opens, e.g. Save to USB <-> Cloud) only fades: no height jump, no shaking
    const swapping = list.some((m) => m.target.classList.contains("hidden") && !/(^|\s)hidden(\s|$)/.test(m.oldValue || ""));
    for (const m of list) {
      const el = m.target;
      if (!m.oldValue || !/(^|\s)hidden(\s|$)/.test(m.oldValue) || el.classList.contains("hidden")) continue;
      if (el.closest(".overlay") && el.classList.contains("overlay")) continue;
      const h = el.offsetHeight;
      if (!h) continue;
      if (swapping) {
        el.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 220, easing: "ease" });
        continue;
      }
      el.animate([{ height: "0px", opacity: 0, overflow: "hidden" }, { height: h + "px", opacity: 1, overflow: "hidden" }],
                 { duration: 300, easing: "ease" });
    }
  }).observe(document.body, { subtree: true, attributes: true, attributeFilter: ["class"], attributeOldValue: true });
})();
