"use strict";
/* Shared helpers for all CCTV-SYSTEM pages. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* JSON API call. Throws Error(message) on HTTP errors and on {ok:false}; err.data holds the response body. */
async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(url, opt);
  } catch (e) {
    throw new Error("Cannot reach CCTV-SYSTEM. Check the network connection.");
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (res.status === 401 && data && data.login) {        // session ended -> sign in again
    location.href = "/login?next=" + encodeURIComponent(location.pathname);
    throw new Error("Please sign in again");
  }
  if (!res.ok || (data && data.ok === false)) {
    const err = new Error((data && data.error) || `Request failed (${res.status})`);
    err.data = data;
    throw err;
  }
  return data;
}

function toast(message, kind = "") {
  const box = $("#toasts");
  if (!box) return;
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = message;
  box.appendChild(el);
  setTimeout(() => el.remove(), kind === "bad" ? 7000 : 3800);
}

/* ---------- formatting ---------- */
const pad2 = (n) => String(n).padStart(2, "0");

function fmtClock(ts) {
  const d = new Date(ts * 1000);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function fmtDateTime(ts) {
  if (!ts) return "-";
  const d = new Date(ts * 1000);
  return d.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

function fmtSize(bytes) {
  if (!bytes) return "-";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0, v = bytes;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (i === 0 ? v : v.toFixed(v >= 100 ? 0 : 1)) + " " + u[i];
}

function fmtDuration(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec / 60);
  if (m < 60) return m + "m " + pad2(sec % 60) + "s";
  return Math.floor(m / 60) + "h " + pad2(m % 60) + "m";
}

/* ---------- modal windows (stackable, Esc closes the top one) ---------- */
const openWindows = [];

function openWin(id) {
  const el = document.getElementById(id);
  if (!el || el.classList.contains("open")) return;
  el.classList.add("open");
  openWindows.push(id);
  const first = $("input:not([type=radio]):not([type=checkbox]), select", el);
  if (first) setTimeout(() => first.focus(), 30);
}

function closeWin(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.remove("open");
  const i = openWindows.lastIndexOf(id);
  if (i >= 0) openWindows.splice(i, 1);
  el.dispatchEvent(new CustomEvent("closed"));
}

document.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-close]");
  if (!btn) return;
  const overlay = btn.closest(".overlay");
  if (overlay) closeOrApply(overlay.id);
});

/* some windows (Camera Config, Recording Config) apply their changes when they are closed */
function closeOrApply(id) {
  const el = document.getElementById(id);
  const sel = el && el.dataset.apply && (el.dataset.applyIf ? window[el.dataset.applyIf]() : true) && el.dataset.apply;
  const save = sel && document.querySelector(sel);
  if (save && !save.disabled) save.click(); else closeWin(id);
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && openWindows.length) closeOrApply(openWindows[openWindows.length - 1]);
});

/* confirmation window inside the page (instead of the browser's own pop-up): askConfirm(title, text, okLabel, danger) -> Promise<boolean> */
function askConfirm(title, text, okLabel, danger) {
  return new Promise((resolve) => {
    const ov = document.createElement("div");
    ov.className = "overlay top open";
    ov.innerHTML = '<div class="modal confirm" role="alertdialog" aria-modal="true"><header><h2>' + esc(title) + '</h2></header>' +
      '<div class="body"><p class="muted" style="margin:0">' + esc(text) + '</p></div>' +
      '<footer><button class="btn" type="button" data-no>Cancel</button>' +
      '<button class="btn ' + (danger === false ? "primary" : "red") + '" type="button" data-yes>' + esc(okLabel || "Yes") + '</button></footer></div>';
    const done = (v) => { document.removeEventListener("keydown", onKey, true); ov.remove(); resolve(v); };
    const onKey = (e) => { if (e.key === "Escape") { e.stopImmediatePropagation(); e.preventDefault(); done(false); } };
    document.addEventListener("keydown", onKey, true);
    ov.addEventListener("click", (e) => { if (e.target === ov || e.target.closest("[data-no]")) done(false); else if (e.target.closest("[data-yes]")) done(true); });
    document.body.appendChild(ov);
    ov.querySelector("[data-no]").focus();
  });
}

/* set a button busy / idle */
function busy(btn, on, label) {
  if (!btn) return;
  if (on) {
    btn.dataset.label = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spin"></span> ' + esc(label || "Please wait");
  } else {
    btn.disabled = false;
    if (btn.dataset.label !== undefined) btn.innerHTML = btn.dataset.label;
  }
}

function showMsg(el, text, kind) {
  if (!el) return;
  el.className = "msg " + (kind || "");
  el.textContent = text;
  el.classList.toggle("hidden", !text);
}

function radioValue(name, root = document) {
  const el = $(`input[name="${name}"]:checked`, root);
  return el ? el.value : "";
}

function setRadio(name, value, root = document) {
  $$(`input[name="${name}"]`, root).forEach((r) => { r.checked = (r.value === value); });
}

/* ---------- login session ---------- */
/* While a page is open in a signed-in browser, ping the server so the idle timeout never ends the session. */
if (document.body.dataset.logged === "1") {
  setInterval(() => {
    fetch("/api/auth/ping", { method: "POST" }).then((r) => {
      if (r.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname);
    }).catch(() => { /* offline for a moment: try again later */ });
  }, 30000);
}

const logoutBtn = document.getElementById("btnLogout");
if (logoutBtn) {
  logoutBtn.addEventListener("click", async () => {
    try { await fetch("/logout", { method: "POST" }); } catch (e) { /* ignore */ }
    location.href = "/";                    // after logging out you land on the home page
  });
}

/* dark / light toggle (remembered per browser) */
const SUN_ICON = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4.2" fill="#facc15" stroke="#eab308" stroke-width="1.4"/><path d="M12 2.5v2.4M12 19.1v2.4M2.5 12h2.4M19.1 12h2.4M5.3 5.3 7 7M17 17l1.7 1.7M18.7 5.3 17 7M7 17l-1.7 1.7"/></svg>';   // sun: yellow centre circle
(function () {
  const b = document.getElementById("btnTheme");
  if (!b) return;
  const set = (dark) => {
    if (dark) document.documentElement.dataset.theme = "dark"; else delete document.documentElement.dataset.theme;
    b.innerHTML = dark ? "&#9790;" : SUN_ICON;
    try { localStorage.setItem("cctv-theme", dark ? "dark" : "light"); } catch (e) { /* ignore */ }
  };
  b.innerHTML = document.documentElement.dataset.theme === "dark" ? "&#9790;" : SUN_ICON;
  b.addEventListener("click", () => set(document.documentElement.dataset.theme !== "dark"));
})();

/* browser tab icon: white logo; while a file is uploading a green dot blinks instead of the logo */
(function () {
  const link = document.querySelector('link[rel="icon"]');
  if (!link) return;
  const normal = link.href;
  const dot = "data:image/svg+xml," + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="22" fill="#16a34a"/></svg>');
  const blank = "data:image/svg+xml," + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"></svg>');
  let uploading = false, on = true;
  const apply = () => { link.type = "image/svg+xml"; link.href = uploading ? (on ? dot : blank) : normal; };
  setInterval(() => { on = !on; if (uploading) apply(); }, 600);
  async function poll() {
    try {
      const r = await fetch("/api/upload", { credentials: "same-origin" });
      if (r.ok) { const d = await r.json(); const u = !!d.upload; if (u !== uploading) { uploading = u; on = true; apply(); } }
    } catch (e) { /* ignore */ }
  }
  poll(); setInterval(() => { if (!document.hidden) poll(); }, 2000);
})();

/* 3-dot menu (Security, Log out) */
(function () {
  const b = document.getElementById("btnMenu"), pop = document.getElementById("menuPop");
  if (!b || !pop) return;
  const close = () => { pop.classList.add("hidden"); b.setAttribute("aria-expanded", "false"); };
  b.addEventListener("click", (e) => { e.stopPropagation(); const h = pop.classList.toggle("hidden"); b.setAttribute("aria-expanded", String(!h)); });
  document.addEventListener("click", (e) => { if (!pop.contains(e.target)) close(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
})();
