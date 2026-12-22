"use strict";
/* Live Logs page: upload progress, status strip, hard drive button, raw log terminal and per-file tracking. */

const MAX_LINES = 1500;
let rawLast = 0;
let overview = null;
let uploadNow = null;
const hddBtn = $("#hddBtn");           // moved into the status strip by renderStrip()
const openFiles = new Set();      // file ids whose history is expanded

/* ======================================================= upload progress (top of the page) */
function renderUpload(u) {
  uploadNow = u;
  const card = $("#uploadCard");
  card.classList.toggle("hidden", !u);                 // the bar only exists while a file is being uploaded
  if (!u) return;
  const pct = Math.max(0, Math.min(100, u.percent || 0));
  const left = u.speed > 0 ? Math.max(0, (u.total - u.sent) / u.speed) : null;
  $("#upTitle").textContent = "Uploading " + u.name;
  $("#upSpeed").textContent = u.speed > 0 ? fmtSize(u.speed) + "/s" : "starting…";
  $("#upFill").style.width = pct + "%";
  $("#upDetail").textContent = `${fmtSize(u.sent)} of ${fmtSize(u.total)}` +
    (u.source === "usb" ? " · from the USB drive" : " · from RAM") +
    (left !== null ? ` · about ${fmtDuration(left)} left` : "");
  $("#upPct").textContent = pct.toFixed(0) + "%";
}

async function pollUpload() {
  try {
    const d = await api("GET", "/api/upload");
    renderUpload(d.upload);
  } catch (e) { /* keep the last picture; the next poll retries */ }
}

/* ======================================================= status strip */
function chip(kind, text) {
  return `<span class="chip ${kind}">${esc(text)}</span>`;
}

function camStateText(s) {
  return { recording: "Recording", offline: "Offline", connecting: "Connecting", off: "Off" }[s] || s;
}

function renderRam(r) {
  const box = $("#ramBox");
  if (!box) return;
  if (!r || !r.total) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  const pct = Math.min(100, Math.round(100 * r.used / r.total));
  box.className = "ram " + (pct >= 85 ? "bad" : pct >= 60 ? "warn" : "ok");
  $("#ramPct").textContent = pct + "% full";
  $("#ramFill").style.width = Math.max(pct, r.used > 0 ? 2 : 0) + "%";
  $("#ramBar").setAttribute("aria-valuenow", pct);
  $("#ramUsed").textContent = r.used > 0 ? fmtSize(r.used) : "0 MB";
  $("#ramFree").textContent = fmtSize(Math.max(0, r.total - r.used));
  $("#ramTotal").textContent = fmtSize(r.total);
}

function renderStrip() {
  const o = overview;
  if (!o) return;
  const parts = [];

  parts.push(o.net.internet ? chip("ok", "Internet OK") : chip("bad", "No internet"));
  if (o.net.internet && !o.net.cloud_ok) parts.push(chip("bad", "Cloud API problem: " + (o.net.cloud_error || "unknown")));

  parts.push(o.usb.present ? chip("ok", "USB connected") : chip("bad", "USB not found"));
  if (o.usb.pending_flag) parts.push(chip("warn", `${o.usb.pending_flag} file(s) waiting on USB`));

  renderRam(o.ram);
  parts.push(chip(o.ram.pending ? "warn" : "off", `${o.ram.pending} waiting in RAM`));

  o.cameras.forEach((c) => {
    const kind = { recording: "ok", offline: "bad", connecting: "warn", off: "off" }[c.state] || "off";
    parts.push(chip(kind, `${c.name}: ${camStateText(c.state)}`));
  });
  $("#strip").innerHTML = parts.join("");
  $("#strip").appendChild(hddBtn);                          // the hard drive button is always at the right end
  hddBtn.classList.remove("hidden");
}

async function pollOverview() {
  try {
    overview = await api("GET", "/api/overview");
    renderStrip();
    renderCamTabs();
  } catch (e) { /* ignore */ }
}

/* ======================================================= hard drive button */
const HDD = {
  active: ["active", "Hard drive: Active"],
  sleep: ["sleep", "Hard drive: Sleeping"],
  disconnected: ["disconnected", "Hard drive: Not connected"],
  unknown: ["unknown", "Hard drive: Check"],
};

hddBtn.addEventListener("click", async () => {
  const btn = hddBtn;
  btn.disabled = true;
  $("#hddLabel").textContent = "Checking…";
  try {
    const d = await api("GET", "/api/hdd");
    const [cls, label] = HDD[d.state] || HDD.unknown;
    btn.className = "hdd-btn " + cls;
    $("#hddLabel").textContent = label;
    btn.title = (d.device || "") + (d.detail ? "\n" + d.detail : "");
  } catch (e) {
    btn.className = "hdd-btn unknown";
    $("#hddLabel").textContent = "Hard drive: could not check";
    toast(e.message, "bad");
  }
  btn.disabled = false;
});

/* ======================================================= raw log terminal */
const term = $("#rawLog");
let zoom = 13;
try { zoom = Math.max(9, Math.min(28, parseInt(localStorage.getItem("rawZoom"), 10) || 13)); } catch (e) { /* storage blocked */ }

function applyZoom() {
  term.style.fontSize = zoom + "px";
  try { localStorage.setItem("rawZoom", String(zoom)); } catch (e) { /* storage blocked */ }
  if ($("#rawScroll").checked) term.scrollTop = term.scrollHeight;
}
$("#zoomIn").addEventListener("click", () => { zoom = Math.min(28, zoom + 1); applyZoom(); });
$("#zoomOut").addEventListener("click", () => { zoom = Math.max(9, zoom - 1); applyZoom(); });
applyZoom();

/* [02:18:45-PM] [CAMERA] ✅ message  ->  coloured pieces */
function lineMatches(text) {
  return camFilter === "all" || String(text).toLowerCase().includes(camFilter.toLowerCase());
}

function lineHtml(l) {
  if (!lineMatches(l.text)) return "";
  if (l.kind === "head") return `<div class="tl head">${esc(l.text)}</div>`;
  if (l.kind === "sep") return `<div class="tl sep">${esc(l.text)}</div>`;
  const m = /^(\[[^\]]+\]) (\[[^\]]+\]) ?([\s\S]*)$/.exec(l.text);
  if (!m) return `<div class="tl ${esc(l.level)}">${esc(l.text)}</div>`;
  return `<div class="tl ${esc(l.level)}"><span class="tt">${esc(m[1])}</span> <span class="tg tg-${esc(l.tag)}">${esc(m[2])}</span> ${esc(m[3])}</div>`;
}

const rawBuf = [];
function redrawRaw() {
  term.innerHTML = rawBuf.map(lineHtml).join("");
  if ($("#rawScroll").checked) term.scrollTop = term.scrollHeight;
}

async function pollRaw() {
  if (!$("#rawFold").open) return;
  try {
    const d = await api("GET", "/api/rawlogs?since=" + rawLast);
    if (!d.logs.length) return;
    rawLast = d.logs[d.logs.length - 1].id;
    rawBuf.push(...d.logs);
    if (rawBuf.length > MAX_LINES) rawBuf.splice(0, rawBuf.length - MAX_LINES);
    term.insertAdjacentHTML("beforeend", d.logs.map(lineHtml).join(""));
    while (term.childElementCount > MAX_LINES) term.firstElementChild.remove();
    if ($("#rawScroll").checked) term.scrollTop = term.scrollHeight;
  } catch (e) { /* ignore */ }
}
$("#rawFold").addEventListener("toggle", () => { if ($("#rawFold").open) { term.innerHTML = ""; rawBuf.length = 0; rawLast = 0; pollRaw(); } });

/* full screen: the raw log fills the whole screen, a red button leaves it again */
const termBox = $(".term");
function setFull(on) {
  termBox.classList.toggle("fs", on);
  $("#exitFull").classList.toggle("hidden", !on);
  $("#rawFold").classList.toggle("is-fs", on);
  if (on && termBox.requestFullscreen && !document.fullscreenElement) termBox.requestFullscreen().catch(() => {});
  if (!on && document.fullscreenElement) document.exitFullscreen().catch(() => {});
  if ($("#rawScroll").checked) term.scrollTop = term.scrollHeight;
}
$("#fullBtn").addEventListener("click", () => setFull(true));
$("#exitFull").addEventListener("click", () => setFull(false));
document.addEventListener("fullscreenchange", () => { if (!document.fullscreenElement && termBox.classList.contains("fs")) setFull(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && termBox.classList.contains("fs")) setFull(false); });

/* ======================================================= down time history */
const DT_LABEL = {
  red: ["Power cut", "Power off duration"],
  yellow: ["Graceful shutdown", "Shutdown duration"],
  orange: ["No internet", "No internet duration"],
};

function dtRow(r, color) {
  const [label, durLabel] = DT_LABEL[color] || ["", "Duration"];
  const end = r.end ? fmtDateTime(r.end) : "still going on";
  const dur = fmtDuration(Math.max(0, (r.end || Date.now() / 1000) - r.start));
  const note = r.note ? ` <span class="muted">${esc(r.note)}</span>` : "";
  return `<div class="dt-row"><span class="dd ${color}"></span>
    <span><b>${label}</b>${note}<br><span class="dt-time">${fmtDateTime(r.start)} to ${esc(end)}</span></span>
    <span class="dur">${durLabel}: ${esc(dur)}</span></div>`;
}

async function pollDowntime() {
  try {
    const d = await api("GET", "/api/downtime");
    // power cut (red dot) and graceful shutdown (yellow dot) share one group
    const both = [...(d.power || []).map((r) => [r, "red"]), ...(d.graceful || []).map((r) => [r, "yellow"])]
      .sort((a, b) => b[0].start - a[0].start);
    $("#dtPowerN").textContent = both.length;
    $("#dtPowerList").innerHTML = both.length ? both.map(([r, c]) => dtRow(r, c)).join("") : '<div class="dt-empty">Nothing recorded.</div>';
    const net = d.internet || [];
    $("#dtNetN").textContent = net.length;
    $("#dtNetList").innerHTML = net.length ? net.map((r) => dtRow(r, "orange")).join("") : '<div class="dt-empty">Nothing recorded.</div>';
  } catch (e) { /* ignore */ }
}

/* ======================================================= file tracking */
const STATUS = {
  recording: ["ok", "Recording"],
  pending: ["warn", "Waiting in RAM"],
  converting: ["warn", "Converting"],
  split: ["off", "Split into parts"],
  uploading: ["warn", "Uploading"],
  uploaded: ["ok", "Uploaded"],
  usb_pending: ["warn", "Waiting on USB"],
  saved_usb: ["ok", "Saved to USB"],
  failed: ["bad", "Failed"],
  dropped: ["bad", "Dropped"],
  stopped: ["off", "Stopped"],
};

function statusCell(f) {
  const [kind, label] = STATUS[f.status] || ["off", f.status || "-"];
  let extra = "";
  const u = uploadNow;
  if (f.status === "uploading" && u && u.name === f.name) {
    extra = `<div style="margin-top:6px"><span class="bar"><i style="width:${Math.min(100, u.percent)}%"></i></span>
      <span class="muted small"> ${u.percent.toFixed(0)}%${u.speed > 0 ? " · " + fmtSize(u.speed) + "/s" : ""}</span></div>`;
  }
  return `<span class="chip ${kind}">${esc(label)}</span>${extra}`;
}

/* colour of the dot in front of every step of a file */
function stepClass(m) {
  m = String(m).toLowerCase();
  if (/fail|could not|error|deleted|dropped|lost/.test(m)) return "st-red";
  if (/re-encod/.test(m)) return "st-pink";
  if (/split|part \d/.test(m)) return "st-yellow";
  if (/convert/.test(m)) return "st-orange";
  if (/saved to usb|uploaded|sent to|finished|done/.test(m) && !/recording finished/.test(m)) return "st-green";
  if (/recording finished/.test(m)) return "st-teal";
  if (/stored in ram|pending/.test(m)) return "st-purple";
  if (/recording started/.test(m)) return "st-blue";
  if (/stopped/.test(m)) return "st-grey";
  return "st-blue";
}

const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function t12(ts) {
  const d = new Date(ts * 1000);
  return `${d.getHours() % 12 || 12}:${pad2(d.getMinutes())} ${d.getHours() < 12 ? "AM" : "PM"}`;
}
/* "26 Nov 2026, 6:30 PM to 6:35 PM" - the real file name is shown when the row is opened */
function fileTitle(f) {
  const a = f.start_ts || f.created;
  if (!a) return f.name || f.id;
  const d = new Date(a * 1000);
  const range = f.end_ts ? `${t12(a)} to ${t12(f.end_ts)}` : `${t12(a)} (recording...)`;
  return `${pad2(d.getDate())} ${MON[d.getMonth()]} ${d.getFullYear()}, ${range}`;
}

let camFilter = "all";          // raw logs
let fileCam = "all";            // file tracking
let filesCache = [];

function renderFiles(all) {
  filesCache = all;
  const files = fileCam === "all" ? all : all.filter((f) => f.camera === fileCam);
  const body = $("#fileRows");
  $("#filesEmpty").classList.toggle("hidden", files.length > 0);
  body.innerHTML = files.map((f) => {
    const open = openFiles.has(f.id);
    const events = (f.events || []).map((e) =>
      `<li class="${stepClass(e.msg)}"><span class="t">${fmtClock(e.ts)}</span>${esc(e.msg)}</li>`).join("");
    return `<tr class="fr${open ? " is-open" : ""}" data-id="${esc(f.id)}">
        <td class="fn">${esc(fileTitle(f))}</td>
        <td>${statusCell(f)}</td>
        <td>${esc(f.camera || "")}</td>
        <td>${fmtSize(f.size)}</td>
        <td>${fmtDateTime(f.updated)}</td>
      </tr>
      <tr class="ev ${open ? "" : "hidden"}" data-for="${esc(f.id)}"><td colspan="5"><div class="real-name">File name: <code>${esc(f.name || "(not named yet)")}</code></div><ul class="timeline">${events}</ul></td></tr>`;
  }).join("");
}

$("#fileRows").addEventListener("click", (e) => {
  const row = e.target.closest("tr.fr");
  if (!row) return;
  const id = row.dataset.id;
  const ev = $(`tr.ev[data-for="${CSS.escape(id)}"]`);
  if (!ev) return;
  const hide = !ev.classList.contains("hidden");
  ev.classList.toggle("hidden", hide);
  row.classList.toggle("is-open", !hide);
  if (hide) openFiles.delete(id); else openFiles.add(id);
});

async function pollFiles() {
  try {
    const d = await api("GET", "/api/files");
    renderFiles(d.files);
  } catch (e) { /* ignore */ }
}

/* ======================================================= camera tabs */
let tabSig = "";
function tabsHtml(names, cur) {
  return ["All", ...names].map((n) => {
    const v = n === "All" ? "all" : n;
    return `<button type="button" role="tab" data-cam="${esc(v)}" class="${v === cur ? "on" : ""}">${esc(n)}</button>`;
  }).join("");
}
function renderCamTabs() {
  if (!overview) return;
  const names = overview.cameras.map((c) => c.name);
  const sig = names.join("|");
  if (sig === tabSig) return;
  tabSig = sig;
  if (camFilter !== "all" && !names.includes(camFilter)) camFilter = "all";
  if (fileCam !== "all" && !names.includes(fileCam)) fileCam = "all";
  $("#camTabs").innerHTML = tabsHtml(names, camFilter);
  $("#fileTabs").innerHTML = tabsHtml(names, fileCam);
}
$("#camTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-cam]");
  if (!b) return;
  camFilter = b.dataset.cam;
  $$("#camTabs button").forEach((x) => x.classList.toggle("on", x === b));
  redrawRaw();
});
$("#fileTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-cam]");
  if (!b) return;
  fileCam = b.dataset.cam;
  $$("#fileTabs button").forEach((x) => x.classList.toggle("on", x === b));
  renderFiles(filesCache);
});

/* ======================================================= start */
function tick() {
  if (document.hidden) return;
  pollOverview();
  pollRaw();
}

tick();
pollUpload();
pollFiles();
pollDowntime();
setInterval(pollDowntime, 15000);
setInterval(tick, 2000);
setInterval(() => { if (!document.hidden) pollUpload(); }, 1000);
setInterval(() => { if (!document.hidden) pollFiles(); }, 4000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { tick(); pollUpload(); pollFiles(); } });

/* ======================================================= Live view (camera preview from the device) */
(function () {
  const win = $("#winLive");
  if (!win) return;
  let camsLive = [], current = null, tokenSeq = 0;
  function stopLive() {
    tokenSeq++;
    $("#liveBox").innerHTML = "<span>Choose a camera</span>";
    $$("#liveTabs button").forEach((b) => b.classList.remove("on"));
    current = null;
  }
  async function startLive(cam, btn) {
    const seq = ++tokenSeq;
    current = cam.id;
    $$("#liveTabs button").forEach((b) => b.classList.toggle("on", b === btn));
    showMsg($("#liveMsg"), "Connecting to " + cam.name + "…", "");
    $("#liveBox").innerHTML = "<span>Connecting…</span>";
    try {
      const d = await api("POST", "/api/live/" + encodeURIComponent(cam.id), {});
      if (seq !== tokenSeq) return;
      const img = new Image();
      img.alt = "Live view of " + cam.name;
      img.onload = () => showMsg($("#liveMsg"), "", "");
      img.onerror = () => { if (seq === tokenSeq) showMsg($("#liveMsg"), "The picture stopped. Press the camera name to start again.", "bad"); };
      img.src = "/api/preview/" + d.token;
      $("#liveBox").innerHTML = ""; $("#liveBox").appendChild(img);
    } catch (e) {
      if (seq === tokenSeq) { $("#liveBox").innerHTML = "<span>No picture</span>"; showMsg($("#liveMsg"), e.message, "bad"); }
    }
  }
  $("#btnLive").addEventListener("click", async () => {
    openWin("winLive");
    try {
      const d = await api("GET", "/api/cameras");
      camsLive = d.cameras || [];
    } catch (e) { showMsg($("#liveMsg"), e.message, "bad"); return; }
    const tabs = $("#liveTabs");
    tabs.innerHTML = "";
    if (!camsLive.length) { $("#liveBox").innerHTML = "<span>No cameras yet</span>"; return; }
    camsLive.forEach((c) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "camtab"; b.textContent = c.name;
      b.addEventListener("click", () => startLive(c, b));
      tabs.appendChild(b);
    });
    if (camsLive.length === 1) startLive(camsLive[0], tabs.firstChild);
  });
  /* closing the window drops the picture, which stops the stream on the device */
  new MutationObserver(() => { if (!win.classList.contains("open")) stopLive(); }).observe(win, { attributes: true, attributeFilter: ["class"] });
})();
