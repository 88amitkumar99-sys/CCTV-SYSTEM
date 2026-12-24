"""Flask web panel + JSON API."""
import logging
import os
import subprocess
import threading
import time
import uuid
from urllib.parse import quote

from flask import Flask, Response, abort, jsonify, redirect, render_template, request

from . import auth, config, ctx, db, dl_sources, downloader, media, onvif, pipeline, recorder, updater
from .logbus import bus
from .providers import gdrive, telegram
from .util import atomic_write_text, mask, now

log = logging.getLogger("web")

PREVIEWS = {}                       # token -> {"url": ..., "expires": ...}
_preview_lock = threading.Lock()
_preview_active = 0
MAX_PREVIEWS = 3


def _clean_previews():
    t = time.time()
    with _preview_lock:
        for k in [k for k, v in PREVIEWS.items() if v["expires"] < t]:
            del PREVIEWS[k]


def _err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


def _hint(secret):
    return ("*" * 6 + secret[-4:]) if secret and len(secret) > 6 else ("*" * 6 if secret else "")


def public_camera(c):
    st = ctx.recorders.status(c["id"], c["enabled"]) if ctx.recorders else {"state": "off", "since": None}
    o = dict(c.get("onvif") or {})
    o["has_password"] = bool(o.pop("password", ""))
    return {"id": c["id"], "name": c["name"], "enabled": c["enabled"], "source": c["source"],
            "rtsp_url": c.get("rtsp_url", ""), "onvif": o, "audio": c.get("audio", True), "status": st,
            "schedule": config.clean_schedule((ctx.cfg.get().get("recording") or {}).get("schedule") if ctx.cfg else None)}


def ram_settings():
    """RAM disk size: what is mounted now, and what the next boot will use (data/ram_mb)."""
    cur = int(round(pipeline.ram_stats()["total"] / (1024 * 1024)))
    want = config.RAM_MB_DEFAULT
    try:
        with open(config.RAM_SIZE_PATH) as f:
            want = int(f.read().strip())
    except (OSError, ValueError):
        want = cur or config.RAM_MB_DEFAULT
    beat = 0.0
    try:
        beat = os.path.getmtime(os.path.join(config.DATA_DIR, "watcher2_alive"))
    except OSError:
        pass
    old = False
    try:
        old = (now() - os.path.getmtime(os.path.join(config.DATA_DIR, "watcher_alive"))) < 60   # an OLD helper (earlier version) still runs
    except OSError:
        pass
    err = ""
    try:
        with open(os.path.join(config.DATA_DIR, "ram_error")) as f:
            err = f.read().strip()
    except OSError:
        pass
    tail = ""
    try:
        with open(os.path.join(config.DATA_DIR, "boot.log"), errors="replace") as f:
            tail = " | ".join(x.strip() for x in f.read().splitlines()[-4:] if x.strip())[-300:]
    except OSError:
        pass
    return {"ram_error": err, "helper_log": tail, "current_mb": cur, "configured_mb": want, "min": config.RAM_MB_MIN, "max": config.RAM_MB_MAX,
            "pending": bool(cur) and abs(cur - want) > 2, "reboot_helper": (now() - beat) < 60, "old_helper": old}  # helper = boot.sh watcher on the host


def public_config(cfg):
    tg, gd = cfg["telegram"], cfg["gdrive"]
    return {
        "recording": cfg["recording"],
        "system": ram_settings(),
        "telegram": {"bot_name": tg["bot_name"], "chat_id": tg["chat_id"], "has_token": bool(tg["bot_token"]),
                     "token_hint": _hint(tg["bot_token"])},
        "gdrive": {"client_id": gd["client_id"], "has_secret": bool(gd["client_secret"]),
                   "secret_hint": _hint(gd["client_secret"]), "folder_name": gd["folder_name"],
                   "per_camera_folders": gd.get("per_camera_folders", True),
                   "connected": bool(gd["refresh_token"])},
        "defaults": {"split_mb": config.DEFAULT_SPLIT_MB,
                     "usb_default_path": config.usb_recordings_path({"recording": {**cfg["recording"],
                                                                                   "usb_path_mode": "default"}})},
    }


def create_app():
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config["JSON_SORT_KEYS"] = False
    app.config["TEMPLATES_AUTO_RELOAD"] = False

    # ------------------------------------------------------------ login (optional panel password)
    # Open pages / APIs: Home, Live Logs and what they need. Everything else asks for the password once one is set.
    public_exact = {"/", "/logs"}
    public_prefix = ("/static/", "/login", "/logout", "/forgot", "/healthz", "/favicon.ico", "/api/auth/",
                     "/api/overview", "/api/rawlogs", "/api/files", "/api/hdd", "/api/logs", "/api/upload", "/api/downtime")

    def _token():
        return request.cookies.get(auth.COOKIE)

    def _set_cookie(resp, token):
        resp.set_cookie(auth.COOKIE, token, httponly=True, samesite="Lax", path="/",
                        max_age=None)                       # browser-session cookie; the server enforces the timeout
        return resp

    def _safe_next(n):
        return n if n and n.startswith("/") and not n.startswith("//") else "/"

    @app.before_request
    def _guard():
        p = request.path
        if request.method == "GET" and p in ("/setup", "/update") and os.path.exists(config.GO_HOME_PATH):
            try:
                fresh = time.time() - os.path.getmtime(config.GO_HOME_PATH) < 900
                os.remove(config.GO_HOME_PATH)
            except OSError:
                fresh = False
            if fresh:                                       # first visit after a restart that the panel started: go Home
                return redirect("/", code=302)
        if p in public_exact or p.startswith(public_prefix):
            return None
        if not ctx.auth.enabled():                          # no password set: everything is open
            return None
        if ctx.auth.valid(_token()):
            return None
        if p.startswith("/api/"):
            return jsonify({"ok": False, "error": "Please sign in again", "login": True}), 401
        target = request.full_path if request.query_string else p
        return redirect("/login?next=" + quote(target.rstrip("?"), safe="/"), code=302)

    @app.context_processor
    def _template_vars():
        en = ctx.auth.enabled() if ctx.auth else False
        return {"auth_enabled": en, "logged_in": bool(en and ctx.auth.valid(_token(), touch=False))}

    @app.after_request
    def _nocache(resp):
        if request.path.startswith("/api/") or request.path in ("/login", "/security", "/forgot"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # ------------------------------------------------------------ pages
    @app.get("/")
    def home():
        cfg = ctx.cfg.get()
        return render_template("home.html", first_run=not cfg["first_run_done"], page="home")

    @app.post("/setup/start")
    def setup_start():
        ctx.cfg.update(lambda c: c.update(first_run_done=True))
        if not ctx.auth.enabled():                          # first Setup: offer a password
            return redirect("/security?first=1", code=303)
        return redirect("/setup", code=303)

    @app.get("/login")
    def login_page():
        nxt = _safe_next(request.args.get("next"))
        if not ctx.auth.enabled() or ctx.auth.valid(_token(), touch=False):
            return redirect(nxt, code=302)
        return render_template("login.html", page="login", next=nxt)

    @app.post("/api/auth/login")
    def auth_login():
        d = request.get_json(force=True, silent=True) or {}
        if not ctx.auth.enabled():
            return jsonify({"ok": True})
        try:
            token = ctx.auth.login(d.get("password") or "", request.remote_addr or "?")
        except PermissionError as e:
            bus.warn("Panel sign-in failed (wrong password)", tag="SYSTEM")
            return _err(str(e), 403)
        return _set_cookie(jsonify({"ok": True}), token)

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        ctx.auth.logout(_token())
        resp = redirect("/", code=303) if request.method == "GET" else jsonify({"ok": True})
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @app.post("/api/auth/ping")
    def auth_ping():
        if ctx.auth.enabled() and not ctx.auth.valid(_token()):
            return jsonify({"ok": False, "login": True}), 401
        return jsonify({"ok": True, "enabled": ctx.auth.enabled()})

    # -- forgot password (code goes to the alerts Telegram bot) --
    def _telegram_ready():
        t = ctx.cfg.get()["telegram"]
        return bool(t["bot_token"] and t["chat_id"])

    @app.get("/forgot")
    def forgot_page():
        if not ctx.auth.enabled():
            return redirect("/", code=302)
        return render_template("forgot.html", page="forgot", telegram_ready=_telegram_ready())

    _reset_sent = {"at": 0.0}

    @app.post("/api/auth/forgot/send")
    def forgot_send():
        if not ctx.auth.enabled():
            return _err("No password is set")
        if not _telegram_ready():
            return _err("Telegram is not set up. Remove the password from the Pi instead (see the Forgot page).")
        if time.time() - _reset_sent["at"] < 30:
            return _err("A code was just sent. Wait a few seconds before asking for a new one.", 429)
        t = ctx.cfg.get()["telegram"]
        code = ctx.auth.start_reset()
        try:
            telegram.send_message(t["bot_token"], t["chat_id"],
                                  f"CCTV-SYSTEM password reset code: {code}\nIt is valid for 10 minutes. "
                                  f"If you did not ask for it, ignore this message.")
        except telegram.TelegramError as e:
            return _err(f"The code could not be sent: {e}")
        _reset_sent["at"] = time.time()
        bus.warn("A panel password reset code was sent to Telegram", tag="SYSTEM")
        return jsonify({"ok": True})

    @app.post("/api/auth/forgot/confirm")
    def forgot_confirm():
        d = request.get_json(force=True, silent=True) or {}
        try:
            ctx.auth.finish_reset(d.get("code"), d.get("password") or "")
        except PermissionError as e:
            return _err(str(e), 403)
        except ValueError as e:
            return _err(str(e))
        bus.ok("The panel password was reset", tag="SYSTEM")
        return _set_cookie(jsonify({"ok": True}), ctx.auth.new_session_after_change())

    # -- update page (from GitHub) --
    @app.get("/update")
    def update_page():
        return render_template("update.html", page="update")

    def _update_info(check):
        out = {"ok": True, "installed": updater.installed(), "state": updater.state(), "repo": updater.REPO,
               "branch": updater.BRANCH, "latest": None, "error": ""}
        if check:
            try:
                out["latest"] = updater.latest(force=bool(check == "force"))
            except Exception as e:
                out["error"] = str(e)
        return out

    @app.get("/api/update/status")
    def update_status():
        return jsonify(_update_info(False))

    @app.post("/api/update/check")
    def update_check():
        return jsonify(_update_info("force"))

    @app.post("/api/update/start")
    def update_start():
        if not updater.start():
            return _err("An update is already running")
        return jsonify({"ok": True})

    @app.post("/api/update/revert")
    def update_revert():
        updater.revert()
        return jsonify({"ok": True})

    # -- security page --
    @app.get("/security")
    def security_page():
        return render_template("security.html", page="security", first=request.args.get("first") == "1")

    @app.get("/api/security")
    def security_status():
        return jsonify({"ok": True, "enabled": ctx.auth.enabled(), "session_minutes": ctx.auth.session_minutes()})

    @app.post("/api/security/password")
    def security_password():
        d = request.get_json(force=True, silent=True) or {}
        had = ctx.auth.enabled()
        if had and not ctx.auth.verify(d.get("current") or ""):
            return _err("The current password is wrong", 403)
        try:
            ctx.auth.set_password(d.get("password") or "", d.get("session_minutes") if not had else None)
        except ValueError as e:
            return _err(str(e))
        bus.info("Panel password " + ("changed" if had else "set"), tag="SYSTEM")
        return _set_cookie(jsonify({"ok": True}), ctx.auth.new_session_after_change())

    @app.post("/api/security/session")
    def security_session():
        d = request.get_json(force=True, silent=True) or {}
        if not ctx.auth.enabled():
            return _err("Set a password first")
        try:
            minutes = ctx.auth.set_session_minutes(d.get("session_minutes"))
        except ValueError as e:
            return _err(str(e))
        return jsonify({"ok": True, "session_minutes": minutes})

    @app.post("/api/security/disable")
    def security_disable():
        d = request.get_json(force=True, silent=True) or {}
        if not ctx.auth.verify(d.get("current") or ""):
            return _err("The current password is wrong", 403)
        ctx.auth.disable()
        bus.warn("Panel password removed", tag="SYSTEM")
        resp = jsonify({"ok": True})
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @app.get("/setup")
    def setup_page():
        return render_template("setup.html", page="setup")

    @app.get("/logs")
    def logs_page():
        return render_template("logs.html", page="logs")

    @app.get("/downloads")
    def downloads_page():
        return render_template("downloads.html", page="downloads")

    @app.get("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.png")

    @app.get("/healthz")
    def healthz():
        return "ok"

    # ------------------------------------------------------------ cameras
    def _read_camera_payload(data, old=None):
        name = (data.get("name") or "").strip()
        if not name:
            raise ValueError("Please enter a camera name")
        if len(name) > 40:
            raise ValueError("Camera name is too long (max 40 characters)")
        source = data.get("source")
        cam = {"name": name, "source": source, "audio": bool(data.get("audio", True))}
        if source == "rtsp":
            cam["rtsp_url"] = media.validate_url(data.get("rtsp_url"))
            cam["onvif"] = {}
        elif source == "onvif":
            o = data.get("onvif") or {}
            host = (o.get("host") or "").strip()
            if not host:
                raise ValueError("Please select an ONVIF camera or enter its IP address")
            password = o.get("password", "")
            if not password and old and old.get("onvif"):
                password = old["onvif"].get("password", "")
            port = o.get("port")
            cam["onvif"] = {"host": host, "port": int(port) if str(port or "").isdigit() else None,
                            "username": (o.get("username") or "").strip(), "password": password,
                            "profile_token": o.get("profile_token") or ""}
            cam["rtsp_url"] = ""
        else:
            raise ValueError("Please choose RTSP or ONVIF")
        return cam

    @app.get("/api/cameras")
    def cameras_list():
        return jsonify({"cameras": [public_camera(c) for c in ctx.cfg.cameras()]})

    @app.post("/api/cameras")
    def cameras_add():
        try:
            cam = _read_camera_payload(request.get_json(force=True) or {})
        except ValueError as e:
            return _err(str(e))
        cam.update(id=ctx.cfg.new_camera_id(), enabled=True, created=now())
        ctx.cfg.update(lambda c: c["cameras"].append(cam))
        ctx.recorders.sync_async()
        return jsonify({"ok": True, "camera": public_camera(cam)})

    @app.put("/api/cameras/<cid>")
    def cameras_edit(cid):
        old = ctx.cfg.camera(cid)
        if not old:
            return _err("Camera not found", 404)
        try:
            new = _read_camera_payload(request.get_json(force=True) or {}, old)
        except ValueError as e:
            return _err(str(e))

        def apply(c):
            for cam in c["cameras"]:
                if cam["id"] == cid:
                    cam.update(new)
        ctx.cfg.update(apply)
        ctx.recorders.sync_async()
        return jsonify({"ok": True})

    @app.delete("/api/cameras/<cid>")
    def cameras_delete(cid):
        cam = ctx.cfg.camera(cid)
        if not cam:
            return _err("Camera not found", 404)
        ctx.cfg.update(lambda c: c.update(cameras=[x for x in c["cameras"] if x["id"] != cid]))
        ctx.recorders.sync_async()
        return jsonify({"ok": True})

    @app.post("/api/cameras/<cid>/toggle")
    def cameras_toggle(cid):
        cam = ctx.cfg.camera(cid)
        if not cam:
            return _err("Camera not found", 404)
        enabled = bool((request.get_json(force=True) or {}).get("enabled"))

        def apply(c):
            for x in c["cameras"]:
                if x["id"] == cid:
                    x["enabled"] = enabled
        ctx.cfg.update(apply)
        bus.info(f"Camera '{cam['name']}' turned {'ON' if enabled else 'OFF'}")
        ctx.recorders.sync_async()
        return jsonify({"ok": True, "enabled": enabled})

    # ------------------------------------------------------------ camera test + preview
    @app.post("/api/camera/test")
    def camera_test():
        data = request.get_json(force=True) or {}
        _clean_previews()
        profiles, chosen = None, None
        try:
            if data.get("source") == "onvif":
                o = data.get("onvif") or {}
                if not (o.get("host") or "").strip():
                    return _err("Select a camera or enter its IP address first")
                password = o.get("password", "")
                if not password and data.get("camera_id"):
                    old = ctx.cfg.camera(data["camera_id"])
                    password = (old or {}).get("onvif", {}).get("password", "")
                port = int(o["port"]) if str(o.get("port") or "").isdigit() else None
                info = onvif.get_profiles(o["host"], port, o.get("username", ""), password)
                profiles = info["profiles"]
                chosen = o.get("profile_token")
                if chosen not in [p["token"] for p in profiles]:
                    chosen = profiles[0]["token"]
                uri = onvif.get_stream_uri(info["media_url"], chosen, o.get("username", ""), password)
                url = onvif.with_credentials(uri, o.get("username", ""), password, host=o["host"].partition(":")[0])
            else:
                url = media.validate_url(data.get("rtsp_url"))
        except (onvif.OnvifError, ValueError) as e:
            return jsonify({"ok": False, "error": mask(e), "profiles": profiles, "profile_token": chosen})
        try:
            info = media.probe_stream(url)
        except RuntimeError as e:
            return jsonify({"ok": False, "error": mask(e), "profiles": profiles, "profile_token": chosen})
        token = uuid.uuid4().hex
        with _preview_lock:
            PREVIEWS[token] = {"url": url, "expires": time.time() + 600}
        return jsonify({"ok": True, "video": info["video"], "audio": info["audio"], "token": token,
                        "profiles": profiles, "profile_token": chosen})

    @app.post("/api/live/<cam_id>")
    def live_start(cam_id):
        """Live view of a saved camera (Live Logs page): returns a token for /api/preview/<token>."""
        cam = ctx.cfg.camera(cam_id)
        if not cam:
            return _err("Camera not found", 404)
        try:
            url = recorder.resolve_url(cam)
        except Exception as e:  # noqa: BLE001
            return _err(f"Cannot open the camera: {mask(e)}")
        _clean_previews()
        token = uuid.uuid4().hex
        with _preview_lock:
            PREVIEWS[token] = {"url": url, "expires": time.time() + 600, "secs": 600}
        return jsonify({"ok": True, "token": token, "name": cam["name"]})

    @app.get("/api/preview/<token>")
    def preview(token):
        global _preview_active
        with _preview_lock:
            entry = PREVIEWS.get(token)
            if not entry or entry["expires"] < time.time():
                abort(404)
            if _preview_active >= MAX_PREVIEWS:
                abort(429)
            _preview_active += 1
        url = entry["url"]
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", *media.input_args(url), "-i", url, "-an",
               "-vf", "fps=5,scale=640:-2", "-q:v", "7", "-f", "mpjpeg", "-boundary_tag", "frame",
               "-flush_packets", "1", "pipe:1"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            with _preview_lock:
                _preview_active -= 1
            abort(500)

        def gen():
            global _preview_active
            end = time.time() + entry.get("secs", 180)
            try:
                fd = proc.stdout.fileno()
                while time.time() < end:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                proc.kill()
                proc.wait()
                with _preview_lock:
                    _preview_active -= 1

        return Response(gen(), mimetype="multipart/x-mixed-replace;boundary=frame",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/onvif/discover")
    def onvif_discover():
        try:
            return jsonify({"ok": True, "cameras": onvif.discover(4.0)})
        except Exception as e:  # noqa: BLE001
            return _err(f"Search failed: {mask(e)}", 500)

    # ------------------------------------------------------------ settings
    @app.get("/api/config")
    def get_config():
        return jsonify(public_config(ctx.cfg.get()))

    @app.put("/api/recording")
    def put_recording():
        d = request.get_json(force=True) or {}
        r = {}
        try:
            r["duration_mode"] = d.get("duration_mode", "15")
            if r["duration_mode"] not in ("15", "30", "custom"):
                raise ValueError("Invalid recording duration")
            r["duration_custom_min"] = int(d.get("duration_custom_min") or 0)
            if r["duration_mode"] == "custom" and not 1 <= r["duration_custom_min"] <= 720:
                raise ValueError("Custom duration must be between 1 and 720 minutes")
            r["split_mode"] = d.get("split_mode", "default")
            if r["split_mode"] not in ("default", "custom"):
                raise ValueError("Invalid split size")
            r["split_custom_mb"] = int(d.get("split_custom_mb") or 0)
            if r["split_mode"] == "custom" and not 5 <= r["split_custom_mb"] <= 49:
                raise ValueError("Custom split size must be between 5 and 49 MB (Telegram limit is 50 MB)")
            r["save_mode"] = d.get("save_mode", "cloud")
            if r["save_mode"] not in ("usb", "cloud"):
                raise ValueError("Invalid save mode")
            r["usb_path_mode"] = d.get("usb_path_mode", "default")
            r["usb_custom_path"] = (d.get("usb_custom_path") or "").strip()
            if r["usb_path_mode"] == "custom":
                p = os.path.normpath(r["usb_custom_path"])
                if not p.startswith("/") or ".." in r["usb_custom_path"].split("/") or p == "/":
                    raise ValueError("Custom USB path must be an absolute folder path, e.g. /mnt/usb/Cameras")
                root = config.USB_ROOT.rstrip("/")
                if not (p == root or p.startswith(root + "/")):
                    raise ValueError(f"The folder must be on the USB drive, so it has to start with {root}")
                r["usb_custom_path"] = p
            r["record_to"] = d.get("record_to", "ram")
            if r["record_to"] not in ("ram", "usb"):
                raise ValueError("Invalid 'Record first to' value")
            r["telegram_large"] = bool(d.get("telegram_large"))
            r["schedule"] = config.clean_schedule(d.get("schedule"))
            r["usb_cleanup"] = config.clean_usb_cleanup(d.get("usb_cleanup"))
            r["compress"] = bool(d.get("compress"))
            r["compress_level"] = d.get("compress_level", "light")
            if r["compress_level"] not in ("light", "medium", "strong"):
                raise ValueError("Invalid video compression level")
            r["cloud_provider"] = d.get("cloud_provider", "telegram")
            if r["cloud_provider"] not in ("telegram", "gdrive"):
                raise ValueError("Invalid cloud provider")
        except (ValueError, TypeError) as e:
            return _err(str(e) if isinstance(e, ValueError) and str(e) else "Please check the values")
        ctx.cfg.update(lambda c: c["recording"].update(r))
        ctx.recorders.sync_async()          # a new duration restarts the recorders
        ctx.uploader.wake.set()
        ctx.preparer.wake.set()
        cfg = ctx.cfg.get()
        dest = ctx.usb.recordings_dir(cfg)
        return jsonify({"ok": True, "usb_present": ctx.usb.present(dest if r["save_mode"] == "usb" else None)})

    # -- RAM size (used after the next reboot) ---------------------------------
    @app.put("/api/system/ram")
    def put_ram():
        d = request.get_json(force=True) or {}
        try:
            mb = int(d.get("mb"))
        except (TypeError, ValueError):
            return _err("Please enter the RAM size in MB")
        if not config.RAM_MB_MIN <= mb <= config.RAM_MB_MAX:
            return _err(f"RAM size must be between {config.RAM_MB_MIN} MB and {config.RAM_MB_MAX} MB")
        atomic_write_text(config.RAM_SIZE_PATH, str(mb))
        bus.info(f"RAM size set to {mb} MB - it is used after the next reboot")
        return jsonify({"ok": True, "system": ram_settings()})

    @app.post("/api/system/restart")
    def post_restart():
        s = ram_settings()
        if not s["reboot_helper"]:
            if s.get("old_helper"):
                return _err("An OLD restart helper is running on the device. Copy the new files and run  sh run.sh  once; it replaces the old helper.")
            return _err("The restart helper is not running. Run  sh run.sh  once on the device (see data/boot.log).")
        updater.mark_go_home()
        atomic_write_text(config.RESTART_REQ_PATH, str(now()))
        bus.warn("Restart requested from the panel - CCTV-SYSTEM restarts in a few seconds (the device itself is not rebooted)")
        return jsonify({"ok": True})

    # -- Telegram ----------------------------------------------------------
    def _tg_values(d):
        saved = ctx.cfg.get()["telegram"]
        return ((d.get("bot_token") or "").strip() or saved["bot_token"], (d.get("chat_id") or "").strip()
                or saved["chat_id"])

    @app.put("/api/telegram")
    def put_telegram():
        d = request.get_json(force=True) or {}
        token, chat = _tg_values(d)
        name = (d.get("bot_name") or "").strip()

        def apply(c):
            c["telegram"].update(bot_name=name, bot_token=token, chat_id=chat)
        ctx.cfg.update(apply)
        out = {"ok": True, "verified": False}
        if token:
            try:
                me = telegram.get_me(token)
                out.update(verified=True, bot_username=me.get("username", ""))
            except telegram.TelegramError as e:
                out["warning"] = f"Saved, but the bot token was not accepted: {e}"
        else:
            out["warning"] = "Saved, but the bot token is empty"
        if token and not chat and "warning" not in out:
            out["warning"] = "Saved. Chat ID is still empty - send a message to your bot and press Detect"
        ctx.alerts.wake.set()
        ctx.uploader.wake.set()
        return jsonify(out)

    @app.post("/api/telegram/detect")
    def telegram_detect():
        token, _ = _tg_values(request.get_json(force=True) or {})
        try:
            found = telegram.detect_chat(token)
        except telegram.TelegramError as e:
            return _err(str(e))
        if not found:
            return _err("No messages found. Open your bot in Telegram, send it any message (e.g. /start), "
                        "then press Detect again")
        return jsonify({"ok": True, **found})

    @app.post("/api/telegram/test")
    def telegram_test():
        token, chat = _tg_values(request.get_json(force=True) or {})
        try:
            telegram.send_message(token, chat, "CCTV-SYSTEM: test message. Telegram is connected.")
        except telegram.TelegramError as e:
            return _err(str(e))
        return jsonify({"ok": True})

    # -- Google Drive ------------------------------------------------------
    @app.put("/api/gdrive")
    def put_gdrive():
        d = request.get_json(force=True) or {}
        secret = (d.get("client_secret") or "").strip()

        def apply(c):
            g = c["gdrive"]
            cid = (d.get("client_id") or "").strip()
            if cid != g["client_id"] or (secret and secret != g["client_secret"]):
                g["refresh_token"] = ""                 # other OAuth client -> authorise again
                g["folder_ids"] = {}
            g["client_id"] = cid
            if secret:
                g["client_secret"] = secret
            folder = (d.get("folder_name") or "CCTV-SYSTEM").strip() or "CCTV-SYSTEM"
            if folder != g["folder_name"]:
                g["folder_ids"] = {}
            g["folder_name"] = folder
            g["per_camera_folders"] = bool(d.get("per_camera_folders", True))
        ctx.cfg.update(apply)
        return jsonify({"ok": True})

    @app.post("/api/gdrive/auth/start")
    def gdrive_auth_start():
        g = ctx.cfg.get()["gdrive"]

        def on_token(refresh, access, expires):
            ctx.cfg.update(lambda c: c["gdrive"].update(refresh_token=refresh, folder_ids={}))
            gdrive.tokens.set(ctx.cfg.get()["gdrive"], access, expires)
            bus.ok("Google Drive is connected")

        try:
            st = gdrive.device_auth.start(g["client_id"], g["client_secret"], on_token)
        except gdrive.DriveError as e:
            return _err(str(e))
        return jsonify({"ok": True, "flow": st})

    @app.get("/api/gdrive/auth/status")
    def gdrive_auth_status():
        g = ctx.cfg.get()["gdrive"]
        return jsonify({"ok": True, "connected": bool(g["refresh_token"]), "flow": gdrive.device_auth.status()})

    @app.post("/api/gdrive/test")
    def gdrive_test():
        try:
            gdrive.check(ctx.cfg.get()["gdrive"])
        except gdrive.DriveError as e:
            return _err(str(e))
        return jsonify({"ok": True})

    @app.post("/api/gdrive/disconnect")
    def gdrive_disconnect():
        ctx.cfg.update(lambda c: c["gdrive"].update(refresh_token="", folder_ids={}))
        gdrive.tokens.clear()
        gdrive.device_auth.reset()
        return jsonify({"ok": True})

    # ------------------------------------------------------------ logs / status
    @app.get("/api/downtime")
    def get_downtime():
        return jsonify({"ok": True, **{k: db.get_downtime(k) for k in ("power", "graceful", "internet")}})

    @app.get("/api/overview")
    def overview():
        cams = [{"id": c["id"], "name": c["name"], **ctx.recorders.status(c["id"], c["enabled"])}
                for c in ctx.cfg.cameras()]
        ram = pipeline.ram_stats()
        return jsonify({
            "cameras": cams,
            "net": ctx.net.status(),
            "usb": ctx.usb.status(),
            "ram": {**ram, "live": len(os.listdir(config.LIVE_DIR)) if os.path.isdir(config.LIVE_DIR) else 0,
                    "pending": len(pipeline.list_pending())},
            "upload": ctx.uploader.status(),
            "now": now(),
        })

    @app.get("/api/logs")
    def api_logs():
        since = request.args.get("since", 0, type=int)
        return jsonify({"logs": db.get_logs(since, 300)})

    @app.get("/api/upload")
    def api_upload():
        return jsonify({"ok": True, "upload": ctx.uploader.status()})

    @app.get("/api/rawlogs")
    def api_rawlogs():
        since = request.args.get("since", 0, type=int)
        return jsonify({"logs": bus.since(since, 800)})

    @app.get("/api/rawlogs/download")
    def api_rawlogs_download():
        name = f"cctv-system_{time.strftime('%Y-%m-%d_%H-%M')}.log"
        return Response(bus.text(), mimetype="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/hdd")
    def api_hdd():
        """Live state of the USB hard drive (does not wake a sleeping drive)."""
        return jsonify({"ok": True, **ctx.usb.hdd_status()})

    @app.get("/api/files")
    def api_files():
        ctx.recorders.reap_stale()
        return jsonify({"files": db.get_files(100)})

    # ------------------------------------------------------------ Download Recording (needs the panel password)
    downloader.register(app)
    dl_sources.register(app)

    return app
