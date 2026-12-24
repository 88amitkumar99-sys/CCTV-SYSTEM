"use strict";
/* Login, forgot password and Security pages. */

function safeNext(next) {
  return next && next.startsWith("/") && !next.startsWith("//") ? next : "/";
}

/* ---------------------------------------------------------------- login */
const loginForm = $("#loginForm");
if (loginForm) {
  loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#authGo");
    showMsg($("#authErr"), "");
    busy(btn, true, "Signing in...");
    try {
      await api("POST", "/api/auth/login", { password: $("#pw").value });
      location.href = safeNext(loginForm.dataset.next);
    } catch (err) {
      showMsg($("#authErr"), err.message, "bad");
      $("#pw").select();
    }
    busy(btn, false);
  });
}

/* ---------------------------------------------------------------- forgot password */
const forgotCard = $("#forgotCard");
if (forgotCard && forgotCard.dataset.telegram === "1") {
  const sendCode = async (btn) => {
    showMsg($("#authErr"), "");
    busy(btn, true, "Sending...");
    try {
      await api("POST", "/api/auth/forgot/send");
      $("#fgStep1").classList.add("hidden");
      $("#fgStep2").classList.remove("hidden");
      toast("Code sent. Check Telegram.", "ok");
      $("#fgCode").focus();
    } catch (err) { showMsg($("#authErr"), err.message, "bad"); }
    busy(btn, false);
  };
  $("#fgSend").addEventListener("click", (e) => sendCode(e.currentTarget));
  $("#fgResend").addEventListener("click", (e) => sendCode(e.currentTarget));
  $("#fgStep2").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#fgSave");
    showMsg($("#authErr"), "");
    if ($("#fgPw1").value !== $("#fgPw2").value) { showMsg($("#authErr"), "The two passwords are not the same", "bad"); return; }
    busy(btn, true, "Saving...");
    try {
      await api("POST", "/api/auth/forgot/confirm", { code: $("#fgCode").value.trim(), password: $("#fgPw1").value });
      location.href = "/setup";
    } catch (err) { showMsg($("#authErr"), err.message, "bad"); }
    busy(btn, false);
  });
}

/* ---------------------------------------------------------------- security page */
const secRoot = $("#secRoot");
if (secRoot) {
  const sessValue = (name, customInput) => {
    const v = radioValue(name);
    return v === "custom" ? customInput.value : v;
  };
  const wireCustom = (name, box) => {
    const upd = () => box.classList.toggle("hidden", radioValue(name) !== "custom");
    $$(`input[name="${name}"]`).forEach((r) => r.addEventListener("change", upd));
    upd();
  };
  wireCustom("createSess", $("#createCustomBox"));
  wireCustom("manageSess", $("#manageCustomBox"));

  const setSessionRadios = (minutes) => {
    const preset = ["30", "60", "180"].includes(String(minutes));
    setRadio("manageSess", preset ? String(minutes) : "custom");
    $("#manageCustom").value = preset ? "" : minutes;
    $("#manageCustomBox").classList.toggle("hidden", preset);
  };

  async function refresh() {
    const s = await api("GET", "/api/security");
    $("#secCreate").classList.toggle("hidden", s.enabled);
    $("#secManage").classList.toggle("hidden", !s.enabled);
    if (s.enabled) setSessionRadios(s.session_minutes);
    if (secRoot.dataset.first === "1" && !s.enabled) {
      $("#secCreateTitle").textContent = "Protect your panel with a password";
    } else {
      $("#secSkip").classList.add("hidden");
    }
    return s;
  }

  $("#secSkip").addEventListener("click", () => { location.href = "/setup"; });

  $("#secCreateBtn").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    showMsg($("#createErr"), "");
    if ($("#newPw1").value !== $("#newPw2").value) { showMsg($("#createErr"), "The two passwords are not the same", "bad"); return; }
    busy(btn, true, "Saving...");
    try {
      await api("POST", "/api/security/password", {
        password: $("#newPw1").value, session_minutes: sessValue("createSess", $("#createCustom")),
      });
      if (secRoot.dataset.first === "1") { location.href = "/setup"; return; }
      toast("Password saved", "ok");
      location.reload();
    } catch (err) { showMsg($("#createErr"), err.message, "bad"); }
    busy(btn, false);
  });

  $("#sessSave").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    showMsg($("#sessMsg"), "");
    busy(btn, true, "Saving...");
    try {
      await api("POST", "/api/security/session", { session_minutes: sessValue("manageSess", $("#manageCustom")) });
      showMsg($("#sessMsg"), "Session time saved.", "ok");
    } catch (err) { showMsg($("#sessMsg"), err.message, "bad"); }
    busy(btn, false);
  });

  $("#chSave").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    showMsg($("#chMsg"), "");
    if ($("#chPw1").value !== $("#chPw2").value) { showMsg($("#chMsg"), "The two new passwords are not the same", "bad"); return; }
    busy(btn, true, "Saving...");
    try {
      await api("POST", "/api/security/password", { current: $("#curPw").value, password: $("#chPw1").value });
      ["#curPw", "#chPw1", "#chPw2"].forEach((s) => { $(s).value = ""; });
      showMsg($("#chMsg"), "Password changed.", "ok");
    } catch (err) { showMsg($("#chMsg"), err.message, "bad"); }
    busy(btn, false);
  });

  $("#offBtn").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    showMsg($("#offMsg"), "");
    if (!(await askConfirm("Remove the password?", "Everybody on your network can then open Setup and Downloads.", "Remove password"))) return;
    busy(btn, true, "Removing...");
    try {
      await api("POST", "/api/security/disable", { current: $("#offPw").value });
      location.reload();
    } catch (err) { showMsg($("#offMsg"), err.message, "bad"); }
    busy(btn, false);
  });

  refresh().catch((err) => toast(err.message, "bad"));
}
