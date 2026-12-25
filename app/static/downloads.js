"use strict";
/* Download Recording: Telegram status + login, scan, choose files, download with live progress. */

const DL = { settings: {}, groups: [], month: false, loggedIn: false, polling: false, view: "filter", loginStep: "",
  src: "telegram", gdPath: "", drive: null };
try { const t = localStorage.getItem("dlSrc"); if (["telegram", "gdrive", "usb"].includes(t)) DL.src = t; } catch (e) { /* storage blocked */ }
const SRC = {
  telegram: { scan: "/api/dl/scan", download: "/api/dl/download" },
  gdrive: { scan: "/api/gd/scan", download: "/api/gd/download" },
  usb: { scan: "/api/usb/scan", download: "" },
};
const THUMB = { telegram: "/api/dl/thumb/", gdrive: "/api/gd/thumb/", usb: "/api/usb/thumb/" };
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
  "November", "December"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const sizeText = (n) => (n ? fmtSize(n) : "0 B");

function view(name) {
  DL.view = name;
  $("#viewFilter").classList.toggle("hidden", name !== "filter");
  $("#viewResult").classList.toggle("hidden", name !== "result");
  $("#viewProgress").classList.toggle("hidden", name !== "progress");
}

/* ================================================================ hours */
function buildHours() {
  for (const ap of ["AM", "PM"]) {
    $("#" + ap.toLowerCase() + "Grid").innerHTML = Array.from({ length: 12 }, (_, i) =>
      `<label class="hour ${ap.toLowerCase()}"><input type="checkbox" value="${i + 1}"><span>${i + 1} ${ap}</span></label>`
    ).join("");
  }
}
const hoursOf = (ap) => $$(`#${ap.toLowerCase()}Grid input:checked`).map((i) => Number(i.value));

function toggleAllHours(ap, btn) {
  const boxes = $$(`#${ap.toLowerCase()}Grid input`);
  const all = boxes.every((b) => b.checked);
  boxes.forEach((b) => { b.checked = !all; });
  btn.textContent = all ? `Select all ${ap}` : `Clear ${ap}`;
}

/* ================================================================ status + settings */
function chips(list) {
  $("#stChips").innerHTML = list.map(([ok, yes, no]) =>
    `<span class="chip ${ok ? "ok" : "bad"}">${esc(ok ? yes : no)}</span>`).join("");
}

// downloads are saved on the USB drive: tell the user before they start when it is missing
function usbWarn(present) {
  DL.usbMissing = !present;
  const m = $("#dlMsg");
  if (!present) showMsg(m, "The USB drive was not found. Downloaded recordings are saved on the USB drive, so connect it before you start downloading.", "warn");
  else if (m.textContent.startsWith("The USB drive was not found")) showMsg(m, "", "");
}

function setSource(src, first) {
  DL.src = src;
  try { localStorage.setItem("dlSrc", src); } catch (e) { /* storage blocked */ }
  $$("#srcTabs button").forEach((b) => b.classList.toggle("on", b.dataset.src === src));
  document.body.classList.toggle("src-usb", src === "usb");
  $("#savePanel").classList.toggle("hidden", src === "usb");
  $("#btnStart").textContent = src === "usb" ? "Download selected" : "Start downloading";
  showMsg($("#scanMsg"), "", "");
  $("#btnScan").textContent = src === "usb" ? "Find videos" : "Scan files";
  $("#dPath").value = src === "gdrive" && DL.gdPath ? DL.gdPath : (DL.settings.download_path || "");
  $("#btnLogin").textContent = src === "gdrive" ? "Log in to Google Drive" : "Log in to Telegram";
  $("#btnSettings").textContent = src === "gdrive" ? "Google Drive settings" : "Telegram settings";
  if (src === "usb") { $("#btnLogin").classList.add("hidden"); $("#btnSettings").classList.add("hidden"); $("#noLib").classList.add("hidden"); }
  if (!first && DL.view !== "progress") { view("filter"); showMsg($("#dlMsg"), "", ""); }
  refreshStatus();
}

async function refreshStatus() {
  const src = DL.src;
  try {
    if (src === "telegram") {
      const d = await api("GET", "/api/dl/status");
      if (DL.src !== src) return;
      chips([[d.internet, "Internet: online", "Internet: offline"],
             [d.connected, "Telegram server: connected", "Telegram server: not connected"],
             [d.logged_in, "Telegram login: signed in", "Telegram login: signed out"],
             [d.usb_present, "USB drive: connected", "USB drive: not found"]]);
      usbWarn(d.usb_present);
      DL.loggedIn = !!d.logged_in;
      // signed out: only "Log in to Telegram"; signed in: only "Telegram settings"
      $("#btnLogin").classList.toggle("hidden", DL.loggedIn);
      $("#btnSettings").classList.toggle("hidden", !DL.loggedIn);
      showMsg($("#noLib"), d.telethon_error || "", "bad");
      $("#btnScan").disabled = !!d.telethon_error;
      renderLogin();
      if (d.download && d.download.status === "downloading" && DL.view !== "progress") { renderProgress(d.download); poll(); }
    } else if (src === "gdrive") {
      const d = await api("GET", "/api/gd/status");
      if (DL.src !== src) return;
      DL.drive = d;
      DL.gdPath = d.path;
      if (DL.view === "filter" && !$("#dPath").value) $("#dPath").value = d.path;
      chips([[d.internet, "Internet: online", "Internet: offline"],
             [d.configured && d.working, "Google Drive: connected", d.configured ? "Google Drive: not working" : "Google Drive: not configured"],
             [d.usb_present, "USB drive: connected", "USB drive: not found"]]);
      usbWarn(d.usb_present);
      showMsg($("#noLib"), d.configured ? (d.working ? "" : d.error) : "", "bad");
      $("#btnScan").disabled = !d.configured;
      $("#btnLogin").classList.toggle("hidden", d.configured);
      $("#btnSettings").classList.toggle("hidden", !d.configured);
      if (d.download && d.download.status === "downloading" && DL.view !== "progress") { renderProgress(d.download); poll(); }
    } else {
      const d = await api("GET", "/api/usb/status");
      if (DL.src !== src) return;
      chips([[d.present, "USB drive: connected", "USB drive: not found"]]);
      showMsg($("#noLib"), "", "");
      $("#btnScan").disabled = !d.present;
    }
  } catch (e) { /* offline for a moment: the next round tries again */ }
}

async function statusLoop() {
  await refreshStatus();
  setTimeout(statusLoop, 8000);
}

async function loadSettings() {
  const d = await api("GET", "/api/dl/settings");
  DL.settings = d.settings;
  if (DL.src !== "gdrive") $("#dPath").value = d.settings.download_path;
  $("#pathHint").textContent = `The folder has to be on the USB drive (${d.usb_root}). Downloaded recordings are saved here.`;
  showMsg($("#noLib"), d.telethon_error || "", "bad");
}

function hashPlaceholder() {
  const s = DL.settings;
  $("#tgApiHash").placeholder = s.has_api_hash ? `Saved (${s.api_hash_hint}) - leave empty to keep` : "";
}

function openSettings() {
  const s = DL.settings;
  $("#tgApiId").value = s.api_id || "";
  $("#tgApiHash").value = "";
  hashPlaceholder();
  $("#tgPhone").value = s.phone || "";
  $("#tgChat").value = s.chat_target || "";
  showMsg($("#tgMsg"), "", "");
  DL.loginStep = "";
  renderLogin();
  openWin("winTg");
  if (!s.chat_target) useBot(true);
}

async function saveSettings() {
  const body = { api_id: $("#tgApiId").value.trim(), phone: $("#tgPhone").value.trim(), chat_target: $("#tgChat").value.trim() };
  const h = $("#tgApiHash").value.trim();
  if (h) body.api_hash = h;
  const d = await api("PUT", "/api/dl/settings", body);
  DL.settings = d.settings;
  $("#tgApiHash").value = "";
  hashPlaceholder();
  return d;
}

async function useBot(silent) {
  try {
    const d = await api("GET", "/api/dl/bot");
    if (d.username) $("#tgChat").value = d.username;
  } catch (e) {
    if (!silent) showMsg($("#tgMsg"), e.message, "bad");
  }
}

/* ================================================================ Google Drive login window */
let gdTimer = null;
function stopGdPoll() { if (gdTimer) { clearInterval(gdTimer); gdTimer = null; } }
function gdChip(ok) {
  $("#gdChip").className = "chip " + (ok ? "ok" : "bad");
  $("#gdChip").textContent = ok ? "Connected" : "Not connected";
  $("#gdConnect").textContent = ok ? "Reconnect" : "Connect Google Drive";
  $("#gdDisconnect").classList.toggle("hidden", !ok);
}
function openGdrive() {
  const g = (DL.drive && DL.drive.gdrive) || {};
  $("#gdId").value = g.client_id || "";
  $("#gdSecret").value = "";
  $("#gdSecret").placeholder = g.has_secret ? `Saved (${g.secret_hint}) - leave empty to keep` : "";
  $("#gdFolder").value = g.folder_name || "CCTV-SYSTEM";
  $("#gdPerCam").checked = g.per_camera_folders !== false;
  $("#gdFlow").classList.add("hidden");
  showMsg($("#gdMsg"), "", "");
  gdChip(!!g.connected);
  openWin("winGdrive");
}
async function saveGdrive() {
  await api("PUT", "/api/gdrive", { client_id: $("#gdId").value.trim(), client_secret: $("#gdSecret").value.trim(),
    folder_name: $("#gdFolder").value.trim(), per_camera_folders: $("#gdPerCam").checked });
  $("#gdSecret").value = "";
}
async function pollGdrive() {
  try {
    const d = await api("GET", "/api/gdrive/auth/status");
    if (d.connected) {
      stopGdPoll();
      $("#gdFlow").classList.add("hidden");
      gdChip(true);
      showMsg($("#gdMsg"), "Google Drive is connected.", "ok");
      DL.drive = null;
      await refreshStatus();
    } else if (d.flow && d.flow.status === "error") {
      stopGdPoll();
      $("#gdFlow").classList.add("hidden");
      showMsg($("#gdMsg"), d.flow.message || "Authorisation failed", "bad");
    }
  } catch (e) { /* try again */ }
}
function bindGdrive() {
  $("#winGdrive").addEventListener("closed", stopGdPoll);
  $("#gdConnect").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    busy(btn, true, "Starting");
    showMsg($("#gdMsg"), "", "");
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
    } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); } finally { busy(btn, false); }
  });
  $("#gdDisconnect").addEventListener("click", async () => {
    try {
      await api("POST", "/api/gdrive/disconnect");
      gdChip(false);
      showMsg($("#gdMsg"), "Disconnected.", "ok");
      await refreshStatus();
    } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); }
  });
  $("#gdSave").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    busy(btn, true, "Saving");
    try {
      await saveGdrive();
      await refreshStatus();
      toast("Google Drive settings saved", "ok");
      closeWin("winGdrive");
    } catch (err) { showMsg($("#gdMsg"), err.message, "bad"); } finally { busy(btn, false); }
  });
}

/* ================================================================ Telegram login */
function renderLogin() {
  const step = DL.loginStep;
  $("#lgDone").classList.toggle("hidden", !DL.loggedIn);
  $("#lgStart").classList.toggle("hidden", DL.loggedIn);
  $("#lgCode").classList.toggle("hidden", DL.loggedIn || step !== "code");
  $("#lgPass").classList.toggle("hidden", DL.loggedIn || step !== "password");
}

async function verify(body, btn) {
  busy(btn, true, "Checking");
  try {
    const d = await api("POST", "/api/dl/login/verify", body);
    if (d.state === "need_password") {
      DL.loginStep = "password";
      renderLogin();
      showMsg($("#tgMsg"), "Telegram needs your two-step verification password.", "warn");
      $("#lgPwd").focus();
    } else {
      DL.loginStep = "";
      $("#lgOtp").value = "";
      $("#lgPwd").value = "";
      showMsg($("#tgMsg"), "", "");
      toast("Signed in to Telegram", "ok");
      await refreshStatus();
    }
  } catch (e) {
    showMsg($("#tgMsg"), e.message, "bad");
  } finally {
    busy(btn, false);
  }
}

/* ================================================================ result list */
function fileRow(f, iso, ap) {
  return `<label class="frow">
    <input type="checkbox" class="fchk" value="${esc(f.id)}" data-bytes="${f.bytes}" data-date="${iso}" data-ap="${ap}" checked>
    <span class="thumb"><img data-src="${THUMB[DL.src]}${esc(f.id)}" alt=""><i>&#9654;</i></span>
    <span class="fname"><b class="f-day">${esc(f.day || "")}</b><span class="f-time">${esc(f.range || f.label)}</span><span class="f-file">${esc(f.name)}</span></span>
    <span class="fsize">${esc(f.size_str)}</span>
    <span class="usb-act"><button type="button" class="btn small" data-play="${esc(f.id)}" data-name="${esc(f.name)}">&#9654; Play</button>
      <a class="btn small" href="/api/usb/file/${esc(f.id)}?dl=1" download>Download</a></span>
  </label>`;
}

function column(g, ap) {
  const files = ap === "AM" ? g.am : g.pm;
  const size = ap === "AM" ? g.am_size : g.pm_size;
  const rows = files.length ? files.map((f) => fileRow(f, g.iso, ap)).join("") : `<div class="none">No ${ap} files</div>`;
  return `<div class="col ${ap.toLowerCase()}">
    <div class="chead"><b>${ap} &middot; ${esc(size)}</b>
      <label><input type="checkbox" class="chk-ap" data-ap="${ap}" checked ${files.length ? "" : "disabled"}> All</label></div>
    <div class="flist">${rows}</div></div>`;
}

function dateCard(g) {
  const n = g.am.length + g.pm.length;
  return `<div class="dcard" data-date="${g.iso}">
    <div class="dhead">
      <input type="checkbox" class="chk-date" checked aria-label="Select every file of ${esc(g.date)}">
      <button type="button" class="dtoggle"><b>${esc(g.date)}</b><span class="badge">${n} file${n === 1 ? "" : "s"}</span><span class="arrow">&#9656;</span></button>
    </div>
    <div class="dbody hidden"><div class="cols">${column(g, "AM")}${column(g, "PM")}</div></div>
  </div>`;
}

function monthCard(key, list) {
  const [y, m] = key.split("-");
  const files = list.reduce((n, g) => n + g.am.length + g.pm.length, 0);
  return `<div class="month-card" data-month="${key}">
    <div class="mhead">
      <input type="checkbox" class="chk-month" checked aria-label="Select every file of ${MONTHS[+m - 1]} ${y}">
      <button type="button" class="mtoggle"><b>${MONTHS[+m - 1]} ${y}</b><span class="badge">${list.length} day${list.length === 1 ? "" : "s"} &middot; ${files} files</span><span class="arrow">&#9656;</span></button>
    </div>
    <div class="mbody hidden">${list.map(dateCard).join("")}</div>
  </div>`;
}

function openCard(card, open) {
  card.classList.toggle("open", open);
  const body = $(":scope > .dbody, :scope > .mbody", card);
  if (body) body.classList.toggle("hidden", !open);
  if (open) observeThumbs(card);
}

function renderGroups() {
  const root = $("#groups");
  const unchecked = $$("input.fchk", root).filter((b) => !b.checked).map((b) => b.value);
  root.classList.toggle("no-thumbs", !$("#optThumbs").checked);
  if (DL.month) {
    const by = new Map();
    DL.groups.forEach((g) => { const k = g.iso.slice(0, 7); if (!by.has(k)) by.set(k, []); by.get(k).push(g); });
    root.innerHTML = Array.from(by, ([k, list]) => monthCard(k, list)).join("");
    if (by.size === 1) openCard($(".month-card", root), true);
  } else {
    root.innerHTML = DL.groups.map(dateCard).join("");
  }
  unchecked.forEach((id) => {
    const b = root.querySelector(`input.fchk[value="${CSS.escape(id)}"]`);
    if (b) b.checked = false;
  });
  if (DL.groups.length === 1) openCard($(".dcard", root), true);
  const total = DL.groups.reduce((n, g) => n + g.am.length + g.pm.length, 0);
  $("#resCount").textContent = `${total} file${total === 1 ? "" : "s"} on ${DL.groups.length} day${DL.groups.length === 1 ? "" : "s"}`;
  $("#btnMonth").textContent = DL.month ? "Show flat list" : "Group by month";
  refreshAgg();
}

function setTri(box, boxes) {
  if (!box) return;
  const c = boxes.filter((b) => b.checked).length;
  box.checked = boxes.length > 0 && c === boxes.length;
  box.indeterminate = c > 0 && c < boxes.length;
}

function refreshAgg() {
  const root = $("#groups");
  $$(".dcard", root).forEach((card) => {
    const all = $$("input.fchk", card);
    setTri($(".chk-date", card), all);
    ["AM", "PM"].forEach((ap) => setTri($(`.chk-ap[data-ap="${ap}"]`, card), all.filter((b) => b.dataset.ap === ap)));
  });
  $$(".month-card", root).forEach((card) => setTri($(".chk-month", card), $$("input.fchk", card)));
  const sel = $$("input.fchk:checked", root);
  const bytes = sel.reduce((s, b) => s + Number(b.dataset.bytes || 0), 0);
  $("#selBadge").textContent = `Selected: ${sel.length} file${sel.length === 1 ? "" : "s"} · ${sizeText(bytes)}`;
  $("#btnStart").disabled = sel.length === 0;
}

/* thumbnails: loaded only for what is on screen, three at a time */
const thumbQueue = [];
let thumbBusy = 0;
function pumpThumbs() {
  while (thumbBusy < 3 && thumbQueue.length) {
    const img = thumbQueue.shift();
    thumbBusy++;
    const done = () => { thumbBusy--; pumpThumbs(); };
    img.onload = () => { img.classList.add("ok"); done(); };
    img.onerror = done;
    img.src = img.dataset.src;
  }
}
const io = "IntersectionObserver" in window ? new IntersectionObserver((entries) => {
  entries.forEach((en) => {
    if (!en.isIntersecting) return;
    io.unobserve(en.target);
    thumbQueue.push(en.target);
    pumpThumbs();
  });
}, { rootMargin: "200px" }) : null;

function observeThumbs(scope) {
  if (!io || !$("#optThumbs").checked) return;
  $$(".thumb img[data-src]", scope).forEach((img) => { if (!img.src) io.observe(img); });
}

function openPlayer(id, name) {
  const v = $("#player");
  $("#playTitle").textContent = name || "Video";
  $("#playDl").href = `/api/usb/file/${id}?dl=1`;
  v.src = `/api/usb/file/${id}`;
  openWin("winPlay");
  v.play().catch(() => { /* needs a tap, or the browser cannot play this file: Download is next to it */ });
}

function openLightbox(src) {
  $("#lbImg").src = DL.src === "telegram" ? src : src + (src.includes("?") ? "&" : "?") + "big=1";   // sharp, large picture
  $("#lightbox").classList.remove("hidden");
}

/* ================================================================ download progress */
function renderProgress(p) {
  if (p.status === "downloading") {
    if (DL.view !== "progress") {
      view("progress");
      $("#pgSummary").classList.add("hidden");
      $("#pgCancelRow").classList.remove("hidden");
      $("#btnCancel").disabled = false;
      $("#btnCancel").textContent = "Cancel download";
    }
    const done = (p.downloaded_files || 0) + (p.skipped_files || 0);
    $("#pgFile").textContent = p.current_file || "Starting…";
    $("#pgSpeed").textContent = p.download_speed || "";
    $("#pgFileBar").style.width = p.file_percent + "%";
    $("#pgFilePct").textContent = p.file_percent + "%";
    $("#pgTotal").textContent = `${done} of ${p.total_files} files`;
    $("#pgTotalBar").style.width = p.overall_percent + "%";
    $("#pgTotalPct").textContent = p.overall_percent + "%";
    $("#pgBytes").textContent = p.bytes_total ? `${sizeText(p.bytes_done)} of ${sizeText(p.bytes_total)}` : "";
  } else if (p.status === "done" || p.status === "error") {
    if (DL.view !== "progress") return;
    const failed = p.status === "error" || p.failed_files_count > 0;
    $("#pgFile").textContent = p.status === "error" ? "Stopped" : "Finished";
    $("#pgSpeed").textContent = "";
    if (p.status === "done") {
      ["pgFileBar", "pgTotalBar"].forEach((id) => { $("#" + id).style.width = "100%"; });
      $("#pgFilePct").textContent = $("#pgTotalPct").textContent = "100%";
    }
    $("#pgCancelRow").classList.add("hidden");
    showMsg($("#pgSumMsg"), p.message || "Done.", failed ? "bad" : "ok");
    const list = $("#pgFailed");
    list.classList.toggle("hidden", !(p.failed_list_names || []).length);
    list.innerHTML = "<b>Could not be downloaded (tried 3 times):</b><br>" + (p.failed_list_names || []).map(esc).join("<br>");
    $("#pgSummary").classList.remove("hidden");
  } else if (p.status === "idle" && DL.view === "progress") {          // cancelled
    view("filter");
    showMsg($("#dlMsg"), p.message || "Download cancelled.", "warn");
  }
}

async function poll() {
  if (DL.polling) return;
  DL.polling = true;
  try {
    for (;;) {
      let p;
      try { p = (await api("GET", "/api/dl/progress")).progress; } catch (e) { await sleep(3000); continue; }
      renderProgress(p);
      if (p.status !== "downloading") break;
      await sleep(1000);
    }
  } finally {
    DL.polling = false;
  }
}

/* ================================================================ wiring */
function bind() {
  $("#amAll").addEventListener("click", (e) => toggleAllHours("AM", e.currentTarget));
  $("#pmAll").addEventListener("click", (e) => toggleAllHours("PM", e.currentTarget));

  $("#btnSettings").addEventListener("click", () => (DL.src === "gdrive" ? openGdrive() : openSettings()));
  $("#btnLogin").addEventListener("click", () => (DL.src === "gdrive" ? openGdrive() : openSettings()));
  bindGdrive();
  $("#tgUseBot").addEventListener("click", () => useBot(false));
  $("#tgSave").addEventListener("click", async () => {
    try { await saveSettings(); showMsg($("#tgMsg"), "Saved.", "ok"); await refreshStatus(); } catch (e) { showMsg($("#tgMsg"), e.message, "bad"); }
  });
  $("#lgSend").addEventListener("click", async () => {
    const btn = $("#lgSend");
    busy(btn, true, "Sending");
    try {
      await saveSettings();
      const d = await api("POST", "/api/dl/login/send", {});
      if (d.state === "already") {
        toast("You are already signed in", "ok");
        await refreshStatus();
      } else {
        DL.loginStep = "code";
        renderLogin();
        showMsg($("#tgMsg"), "The login code was sent to your Telegram app.", "ok");
        $("#lgOtp").focus();
      }
    } catch (e) {
      showMsg($("#tgMsg"), e.message, "bad");
    } finally {
      busy(btn, false);
    }
  });
  $("#lgVerify").addEventListener("click", () => verify({ otp: $("#lgOtp").value.trim() }, $("#lgVerify")));
  $("#lgVerifyPwd").addEventListener("click", () => verify({ password: $("#lgPwd").value }, $("#lgVerifyPwd")));
  $("#lgOtp").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#lgVerify").click(); });
  $("#lgPwd").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#lgVerifyPwd").click(); });

  $("#optThumbs").addEventListener("change", () => {
    try { localStorage.setItem("dlThumbs", $("#optThumbs").checked ? "1" : "0"); } catch (e) { /* storage blocked */ }
    if (DL.view === "result") { renderGroups(); $$(".dcard.open, .month-card.open").forEach((c) => observeThumbs(c)); }
  });

  $("#btnScan").addEventListener("click", async () => {
    showMsg($("#dlMsg"), "", "");
    showMsg($("#scanMsg"), "", "");
    if (DL.src === "telegram" && !DL.loggedIn) {
      showMsg($("#dlMsg"), "Log in to Telegram first.", "warn");
      openSettings();
      return;
    }
    if (DL.src === "telegram" && !DL.settings.chat_target) {
      showMsg($("#dlMsg"), "Enter the bot username in the Telegram settings first.", "warn");
      openSettings();
      return;
    }
    const btn = $("#btnScan");
    busy(btn, true, DL.src === "usb" ? "Reading the USB drive - please wait" : DL.src === "gdrive" ? "Scanning Google Drive - please wait" : "Scanning Telegram - please wait");
    try {
      const d = await api("POST", SRC[DL.src].scan, {
        start_date: $("#dFrom").value, end_date: $("#dTo").value,
        am_hours: hoursOf("AM"), pm_hours: hoursOf("PM"), download_path: $("#dPath").value.trim(),
      });
      DL.groups = d.groups;
      DL.month = false;
      if (!d.groups.length) { showMsg($("#scanMsg"), DL.src === "usb" ? "No videos found on the USB drive for these filters." : "No recordings found for these filters.", "warn"); return; }
      renderGroups();
      view("result");
      window.scrollTo({ top: 0 });
      if (d.truncated) showMsg($("#dlMsg"), `Showing the newest ${d.max_results} files. Narrow the date range to see the rest.`, "warn");
    } catch (e) {
      showMsg($("#dlMsg"), e.message, "bad");
    } finally {
      busy(btn, false);
    }
  });

  const groups = $("#groups");
  groups.addEventListener("change", (e) => {
    const t = e.target;
    if (t.classList.contains("chk-date")) {
      $$("input.fchk", t.closest(".dcard")).forEach((b) => { b.checked = t.checked; });
    } else if (t.classList.contains("chk-ap")) {
      $$(`input.fchk[data-ap="${t.dataset.ap}"]`, t.closest(".dcard")).forEach((b) => { b.checked = t.checked; });
    } else if (t.classList.contains("chk-month")) {
      $$("input.fchk", t.closest(".month-card")).forEach((b) => { b.checked = t.checked; });
    }
    refreshAgg();
  });
  groups.addEventListener("click", (e) => {
    const play = e.target.closest("[data-play]");
    if (play) { e.preventDefault(); openPlayer(play.dataset.play, play.dataset.name); return; }
    if (e.target.closest(".usb-act")) return;                          // the Download link works by itself
    const img = e.target.closest(".thumb img");
    if (img && img.classList.contains("ok")) { e.preventDefault(); openLightbox(img.src); return; }
    const t = e.target.closest(".dtoggle, .mtoggle");
    if (t) {
      const card = t.closest(".dcard, .month-card");
      openCard(card, !card.classList.contains("open"));
    }
  });

  $("#btnMonth").addEventListener("click", () => { DL.month = !DL.month; renderGroups(); });
  $("#btnSelAll").addEventListener("click", () => { $$("#groups input.fchk").forEach((b) => { b.checked = true; }); refreshAgg(); });
  $("#btnSelNone").addEventListener("click", () => { $$("#groups input.fchk").forEach((b) => { b.checked = false; }); refreshAgg(); });
  const back = () => { showMsg($("#dlMsg"), "", ""); view("filter"); };
  $("#btnBack").addEventListener("click", back);
  $("#btnBack2").addEventListener("click", back);
  $$("#srcTabs button").forEach((b) => b.addEventListener("click", () => { if (b.dataset.src !== DL.src) setSource(b.dataset.src, false); }));
  $("#lgLogout").addEventListener("click", async () => {
    if (!(await askConfirm("Log out of Telegram?", "The Telegram account used for downloading is signed out.", "Log out"))) return;
    try { await api("POST", "/api/dl/logout"); toast("Signed out of Telegram", "ok"); } catch (e) { toast(e.message, "bad"); }
    DL.loggedIn = false;
    closeWin("winTg");
    await refreshStatus();
  });
  $("#winPlay").addEventListener("closed", () => { const v = $("#player"); v.pause(); v.removeAttribute("src"); v.load(); });

  $("#btnStart").addEventListener("click", async () => {
    const ids = $$("#groups input.fchk:checked").map((b) => b.value);
    if (!ids.length) return;
    if (DL.src === "usb") {                                   // USB: the browser downloads each selected file
      ids.forEach((id, i) => setTimeout(() => {
        const a = document.createElement("a");
        a.href = `/api/usb/file/${id}?dl=1`; a.download = ""; document.body.appendChild(a); a.click(); a.remove();
      }, i * 700));
      return;
    }
    const btn = $("#btnStart");
    busy(btn, true, "Starting");
    try {
      await api("POST", SRC[DL.src].download, { ids, download_path: $("#dPath").value.trim() });
      showMsg($("#dlMsg"), "", "");
      renderProgress({ status: "downloading", current_file: "Starting…", file_percent: 0, overall_percent: 0,
        total_files: ids.length, downloaded_files: 0, skipped_files: 0, bytes_done: 0, bytes_total: 0, download_speed: "" });
      poll();
    } catch (e) {
      showMsg($("#dlMsg"), e.message, "bad");
      $("#dlMsg").scrollIntoView({ block: "center" });
    } finally {
      busy(btn, false);
    }
  });

  $("#btnCancel").addEventListener("click", async () => {
    if (!(await askConfirm("Cancel the download?", "Files that are already downloaded stay on the USB drive.", "Stop download"))) return;
    $("#btnCancel").disabled = true;
    $("#btnCancel").textContent = "Cancelling…";
    try { await api("POST", "/api/dl/cancel"); } catch (e) { toast(e.message, "bad"); }
  });
  $("#btnDone").addEventListener("click", async () => {
    try { await api("POST", "/api/dl/reset"); } catch (e) { /* ignore */ }
    showMsg($("#dlMsg"), "", "");
    view("filter");
  });

  $("#lightbox").addEventListener("click", () => $("#lightbox").classList.add("hidden"));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#lightbox").classList.add("hidden"); });
}

(async function init() {
  buildHours();
  bind();
  try { $("#optThumbs").checked = localStorage.getItem("dlThumbs") === "1"; } catch (e) { /* storage blocked */ }
  try { await loadSettings(); } catch (e) { showMsg($("#dlMsg"), e.message, "bad"); }
  setSource(DL.src, true);
  statusLoop();
})();

/* hover over a thumbnail: a larger picture pops up next to the mouse */
(function () {
  const pop = document.createElement("div");
  pop.id = "thumbPop"; pop.className = "thumb-pop hidden";
  pop.innerHTML = "<img alt=''>";
  document.body.appendChild(pop);
  const img = pop.firstChild;
  let cur = null, timer = null;
  const place = (e) => {
    const w = pop.offsetWidth || 480, h = pop.offsetHeight || 280;
    let x = e.clientX + 18, y = e.clientY + 18;
    if (x + w > innerWidth - 8) x = e.clientX - w - 18;
    if (y + h > innerHeight - 8) y = Math.max(8, innerHeight - h - 8);
    pop.style.left = Math.max(8, x) + "px"; pop.style.top = Math.max(8, y) + "px";
  };
  document.addEventListener("mouseover", (e) => {
    const t = e.target.closest && e.target.closest(".thumb");
    if (!t || t === cur) return;
    const im = t.querySelector("img");
    if (!im || !im.src) return;
    cur = t;
    clearTimeout(timer);
    timer = setTimeout(() => {
      img.src = DL.src === "telegram" ? im.src : im.src + (im.src.includes("?") ? "&" : "?") + "big=1";
      pop.classList.remove("hidden"); place(e);
    }, 180);
  });
  document.addEventListener("mousemove", (e) => { if (cur && !pop.classList.contains("hidden")) place(e); });
  document.addEventListener("mouseout", (e) => {
    const t = e.target.closest && e.target.closest(".thumb");
    if (!t || (e.relatedTarget && t.contains(e.relatedTarget))) return;
    cur = null; clearTimeout(timer); pop.classList.add("hidden"); img.removeAttribute("src");
  });
})();

/* the "Selected / Download selected" bar is only shown while scrolling down (it hides the list when scrolling up) */
(function () {
  const bar = () => document.querySelector(".dl-actions");
  let last = window.scrollY;
  window.addEventListener("scroll", () => {
    const b = bar(); if (!b) return;
    const y = window.scrollY;
    if (y < last - 6) b.classList.add("away");
    else if (y > last + 6) b.classList.remove("away");
    last = y;
  }, { passive: true });
})();
