"use strict";
/* Update page: check GitHub, download + install the newest version with progress bars, wait for the restart. */
(function () {
  if (!$("#updRoot")) return;
  let latest = null, info = null, timer = null, waiting = false;

  const short = (v) => (v && v.sha ? v.sha.slice(0, 7) : "");
  // date / month / year, then the time (12-hour with AM / PM), e.g. 25/12/2026, 6:33:34 PM
  const when = (s) => {
    try {
      const d = new Date(s);
      if (isNaN(d)) return s || "";
      return d.toLocaleString("en-GB", { day: "2-digit", month: "2-digit", year: "numeric", hour: "numeric", minute: "2-digit",
        second: "2-digit", hour12: true }).replace(/\b(am|pm)\b/, (m) => m.toUpperCase());
    } catch (e) { return s || ""; }
  };
  const mb = (n) => (n / 1048576).toFixed(1) + " MB";
  const label = (v) => v ? `${short(v)}${v.message ? " - " + v.message : ""}${v.date ? " (" + when(v.date) + ")" : ""}` : "";

  function paint() {
    $("#verNow").textContent = info && info.installed ? label(info.installed) : "Original version (from the image)";
    $("#verRepo").textContent = info ? `github.com/${info.repo} (${info.branch})` : "-";
    if (latest) {
      const same = info && info.installed && info.installed.sha === latest.sha;
      $("#verNew").textContent = label(latest) + (same ? "  - up to date" : "");
    }
    // "Update now" only appears when GitHub has a version that is not installed yet
    const available = !!latest && !(info && info.installed && info.installed.sha === latest.sha);
    $("#btnUpdate").classList.toggle("hidden", !available);
    $("#btnCheck").classList.toggle("hidden", available);   // an update was found: only "Update now" stays
  }

  function bar(id, pct) { $(id).style.width = Math.max(0, Math.min(100, pct)) + "%"; }

  function progress(s) {
    const open = ["downloading", "installing", "restarting", "error"].includes(s.phase);
    $("#updProg").classList.toggle("closed", !open);
    if (!open) return;
    const dl = s.phase === "downloading";
    $("#updTitle").textContent = s.phase === "error" ? "Update failed" : s.phase === "restarting" ? "Update installed" : "Updating";
    if (s.phase === "error") {
      bar("#dlBar", 0); bar("#inBar", 0); $("#dlBar").classList.remove("moving");
      $("#dlInfo").textContent = ""; $("#inInfo").textContent = "";
    } else if (dl) {
      bar("#dlBar", s.total ? s.percent : 8);
      $("#dlBar").classList.toggle("moving", !s.total);
      $("#dlInfo").textContent = s.total ? `${mb(s.downloaded)} of ${mb(s.total)} (${s.percent}%)` : mb(s.downloaded);
      bar("#inBar", 0); $("#inInfo").textContent = "waiting";
    } else {
      $("#dlBar").classList.remove("moving"); bar("#dlBar", 100);
      $("#dlInfo").textContent = "done";
      bar("#inBar", s.phase === "restarting" ? 100 : s.percent);
      $("#inInfo").textContent = s.phase === "restarting" ? "restarting" : s.phase === "installing" ? s.percent + "%" : "";
    }
    $("#updNote").textContent = s.phase === "error" ? s.message
      : s.phase === "restarting" ? s.message + (s.needs_rebuild ? ". This version also needs new packages: run  sh run.sh  once on the device to rebuild the image." : "")
      : s.message;
  }

  async function poll() {
    try {
      const d = await api("GET", "/api/update/status");
      info = d; paint(); progress(d.state);
      if (waiting && d.state.phase === "idle") { location.href = "/"; return; }   // came back after the restart
      if (["downloading", "installing"].includes(d.state.phase)) { timer = setTimeout(poll, 500); return; }
      if (d.state.phase === "restarting") { waiting = true; timer = setTimeout(poll, 2500); return; }
      if (waiting) { location.href = "/"; return; }
    } catch (e) {
      if (waiting) { $("#updNote").textContent = "Restarting... the page reloads when CCTV-SYSTEM is back."; timer = setTimeout(poll, 2500); return; }
    }
  }

  async function check() {
    const btn = $("#btnCheck");
    busy(btn, true, "Checking...");
    showMsg($("#updMsg"), "");
    try {
      const d = await api("POST", "/api/update/check");
      info = d; latest = d.latest; paint();
      if (d.error) showMsg($("#updMsg"), d.error, "bad");
      else if (latest && d.installed && d.installed.sha === latest.sha) showMsg($("#updMsg"), "You already have the newest version.", "ok");
      else if (latest) showMsg($("#updMsg"), "A newer version is available. New version: " + label(latest), "ok");
    } catch (e) { showMsg($("#updMsg"), e.message, "bad"); }
    busy(btn, false);
  }

  $("#btnCheck").addEventListener("click", check);
  $("#btnUpdate").addEventListener("click", async () => {
    const btn = $("#btnUpdate");
    busy(btn, true, "Starting...");
    showMsg($("#updMsg"), "");
    try {
      await api("POST", "/api/update/start");
      clearTimeout(timer); poll();
    } catch (e) { showMsg($("#updMsg"), e.message, "bad"); }
    busy(btn, false);
  });
  $("#btnRevert").addEventListener("click", async () => {
    if (!(await askConfirm("Go back to the original version?", "CCTV-SYSTEM restarts and runs the version that came with the Docker image. Your settings, password and recordings stay.", "Go back"))) return;
    try { await api("POST", "/api/update/revert"); waiting = true; clearTimeout(timer); poll(); }
    catch (e) { showMsg($("#updMsg"), e.message, "bad"); }
  });

  poll();                 // only shows the installed version; GitHub is asked when you press "Check for updates"
})();
