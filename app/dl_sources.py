"""Download Recording, tabs 2 and 3:

* Google Drive  - lists what CCTV-SYSTEM uploaded to Google Drive and downloads it to the USB drive
                  (same filters, same progress window as the Telegram tab; nothing to log in to, the Drive that was
                  connected in Camera Setup is used)
* USB           - lists the videos on the USB drive, plays them in the browser and downloads them to the PC

Both use the file-name parser and the progress object of downloader.py, so there is only one download at a time.
"""
import base64
import logging
import os
import shutil
import threading
import time
from datetime import datetime

import requests
from flask import Response, jsonify, request, send_file

from . import config, ctx, downloader as dl
from .logbus import bus
from .providers import gdrive
from .util import atomic_write_json, mask, read_json

log = logging.getLogger("dl-sources")

DRIVE_SETTINGS = os.path.join(config.DATA_DIR, "dl_drive.json")
VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")
MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska", ".webm": "video/webm",
        ".mov": "video/quicktime", ".avi": "video/x-msvideo"}
MAX_USB_FILES = 5000
MAX_WALK_DEPTH = 6


def _hint(secret):
    return ("*" * 6 + secret[-4:]) if secret and len(secret) > 6 else ("*" * 6 if secret else "")


def drive_default_path():
    return os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME, "Google-Drive-Downloads")


OLD_DRIVE_PATH = os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME, "Google Drive downloads")


def _drive_saved_path():
    p = (read_json(DRIVE_SETTINGS, {}) or {}).get("download_path") or ""
    return drive_default_path() if not p or p.rstrip("/") == OLD_DRIVE_PATH else p


def _err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


def _entries_to_response(entries, truncated, source):
    groups = dl.group_files(entries)
    bus.info(f"Download Recording ({source}): found {len(entries)} file(s) in {len(groups)} day(s)", tag="DOWNLOAD")
    return jsonify({"ok": True, "groups": groups, "total": len(entries), "truncated": truncated,
                    "max_results": dl.MAX_SCAN_RESULTS if source != "USB" else MAX_USB_FILES})


def _filters(d):
    start, end = dl._parse_day(d.get("start_date")), dl._parse_day(d.get("end_date"))
    if start and end and start > end:
        raise dl.DownloaderError("The start date is after the end date.")
    try:
        keys = dl.hour_keys(d.get("am_hours"), d.get("pm_hours"))
    except (ValueError, TypeError) as e:
        raise dl.DownloaderError(str(e))
    return start, end, keys


def _info_from_mtime(path):
    t = datetime.fromtimestamp(os.path.getmtime(path))
    return {"date": t.date(), "hour": t.hour % 12 or 12, "minute": t.minute, "ampm": "AM" if t.hour < 12 else "PM",
            "part": 0, "parts": 0}


# =============================================================================== Google Drive
_drive = {"files": {}, "checked": 0.0, "ok": False, "error": ""}      # files: id -> {"name", "size"}
_drive_lock = threading.Lock()


def _gd():
    return ctx.cfg.get()["gdrive"]


def drive_configured():
    g = _gd()
    return bool(g.get("client_id") and g.get("refresh_token"))


def _public_gdrive():
    g = _gd()
    return {"client_id": g.get("client_id", ""), "has_secret": bool(g.get("client_secret")),
            "secret_hint": _hint(g.get("client_secret", "")), "folder_name": g.get("folder_name", "CCTV-SYSTEM"),
            "per_camera_folders": g.get("per_camera_folders", True), "connected": bool(g.get("refresh_token"))}


def _drive_state():
    """(configured, working, error) - the Drive API is asked at most every 30 seconds."""
    if not drive_configured():
        return False, False, "Google Drive is not configured. Set it up in Camera Setup, Recording Config, Cloud Upload."
    if time.time() - _drive["checked"] > 30:
        try:
            gdrive.check(_gd())
            _drive.update(ok=True, error="")
        except gdrive.DriveError as e:
            _drive.update(ok=False, error=str(e))
        _drive["checked"] = time.time()
    return True, _drive["ok"], _drive["error"]


def _list_children(gd, parent):
    token = None
    while True:
        params = {"q": f"'{parent}' in parents and trashed=false", "pageSize": 1000,
                  "fields": "nextPageToken, files(id,name,size,mimeType,thumbnailLink)"}
        if token:
            params["pageToken"] = token
        r = gdrive._req("GET", f"{gdrive.DRIVE}/files", gd, params=params)
        if r.status_code != 200:
            raise dl.DownloaderError(f"Google Drive: {gdrive._err(r)}")
        j = r.json()
        yield from j.get("files", [])
        token = j.get("nextPageToken")
        if not token:
            return


def _find_folder(gd, name):
    q = ("mimeType='application/vnd.google-apps.folder' and trashed=false and 'root' in parents "
         f"and name='{name.replace(chr(39), '')}'")
    r = gdrive._req("GET", f"{gdrive.DRIVE}/files", gd, params={"q": q, "fields": "files(id)", "pageSize": 1})
    if r.status_code != 200:
        raise dl.DownloaderError(f"Google Drive: {gdrive._err(r)}")
    files = r.json().get("files", [])
    return files[0]["id"] if files else None


def drive_scan(start, end, keys):
    gd = _gd()
    try:
        root = _find_folder(gd, gd.get("folder_name") or "CCTV-SYSTEM")
        if root is None:
            raise dl.DownloaderError(f"The folder '{gd.get('folder_name') or 'CCTV-SYSTEM'}' does not exist in Google "
                                     "Drive yet. Nothing has been uploaded there.")
        entries, files, truncated = [], {}, False
        queue = [(root, 0)]
        while queue and not truncated:
            folder, depth = queue.pop(0)
            for f in _list_children(gd, folder):
                if f.get("mimeType") == "application/vnd.google-apps.folder":
                    if depth < 2:
                        queue.append((f["id"], depth + 1))
                    continue
                info = dl.parse_recording(f.get("name", ""))
                if not info or not dl.matches(info, start, end, keys):
                    continue
                if len(entries) >= dl.MAX_SCAN_RESULTS:
                    truncated = True
                    break
                size = int(f.get("size") or 0)
                name = dl.safe_filename(f["name"], f"{f['id']}.mp4")
                files[f["id"]] = {"name": name, "size": size, "thumb": f.get("thumbnailLink") or ""}
                entries.append({"id": f["id"], "name": name, "bytes": size, "info": info})
    except gdrive.DriveError as e:
        raise dl.DownloaderError(f"Google Drive: {e}")
    with _drive_lock:
        _drive["files"] = files
    return entries, truncated


def _drive_one(gd, fid, meta, dest, done_bytes, smooth):
    final = os.path.join(dest, meta["name"])
    part = final + ".part"
    prog = dl.prog
    prog.set(current_file=meta["name"], file_percent=0)
    if os.path.exists(final) and meta["size"] and os.path.getsize(final) == meta["size"]:
        prog.add("skipped_files")
        done_bytes[0] += meta["size"]
        prog.set(bytes_done=done_bytes[0], file_percent=100)
        return "skipped"
    try:
        r = gdrive._req("GET", f"{gdrive.DRIVE}/files/{fid}", gd, params={"alt": "media"}, stream=True, timeout=(15, 60))
        if r.status_code != 200:
            raise OSError(f"Google Drive: {gdrive._err(r)}")
        received, last_t, last_b = 0, time.time(), 0
        total = meta["size"] or int(r.headers.get("Content-Length") or 0)
        with open(part, "wb") as f:
            for chunk in r.iter_content(256 * 1024):
                if prog.cancel.is_set():
                    return "cancelled"
                f.write(chunk)
                received += len(chunk)
                t = time.time()
                if t - last_t >= 0.4:
                    inst = (received - last_b) / (t - last_t)
                    smooth[0] = inst if smooth[0] == 0.0 else 0.35 * inst + 0.65 * smooth[0]
                    prog.set(file_percent=int(received * 100 / total) if total else 0,
                             download_speed=dl.fmt_speed(smooth[0]), bytes_done=done_bytes[0] + received)
                    last_t, last_b = t, received
        if meta["size"] and os.path.getsize(part) != meta["size"]:
            raise OSError("the downloaded file has the wrong size")
        os.replace(part, final)
        done_bytes[0] += received
        prog.set(bytes_done=done_bytes[0], file_percent=100)
        return "success"
    except (OSError, requests.RequestException, gdrive.DriveError) as e:
        log.warning("download of %s failed: %s", meta["name"], mask(e))
        return "failed"
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass


def _drive_worker(ids, dest):
    prog = dl.prog
    try:
        gd = _gd()
        with ctx.usb.session():
            os.makedirs(dest, exist_ok=True)
            metas = {i: _drive["files"].get(i) for i in ids}
            sizes = {i: (m["size"] if m else 0) for i, m in metas.items()}
            prog.set(status="downloading", total_files=len(ids), bytes_total=sum(sizes.values()), bytes_done=0,
                     saved_to=dest, message="")
            need = sum(sizes[i] for i in ids if not os.path.exists(os.path.join(dest, metas[i]["name"])))
            free = shutil.disk_usage(dest).free
            if need + dl.LOW_SPACE_MARGIN > free:
                raise dl.DownloaderError(f"Not enough free space on the drive: {dl.fmt_bytes(need)} needed, "
                                         f"{dl.fmt_bytes(free)} free.")
            done_bytes, smooth = [0], [0.0]
            queue, failed = list(ids), []
            for attempt in range(len(dl.RETRY_WAITS) + 1):
                if attempt:
                    prog.set(current_file=f"Waiting before retry {attempt} of {len(dl.RETRY_WAITS)} "
                                          f"for {len(queue)} file(s)...", download_speed="waiting")
                    end = time.time() + dl.RETRY_WAITS[attempt - 1]
                    while time.time() < end and not prog.cancel.is_set():
                        time.sleep(0.3)
                failed = []
                for i in queue:
                    if prog.cancel.is_set():
                        break
                    if metas[i] is None:
                        failed.append(i)
                        continue
                    res = _drive_one(gd, i, metas[i], dest, done_bytes, smooth)
                    if res == "success":
                        prog.add("downloaded_files")
                        bus.info(f"Downloaded {metas[i]['name']}", tag="DOWNLOAD")
                    elif res == "failed":
                        failed.append(i)
                if prog.cancel.is_set() or not failed:
                    break
                queue = failed
            if prog.cancel.is_set():
                prog.set(status="idle", current_file="", message="Download cancelled.", download_speed="0 KB/s")
                bus.warn("Download cancelled", tag="DOWNLOAD")
                return
            d = prog.get()
            names = [(metas[i] or {}).get("name", i) for i in failed]
            prog.set(status="done", file_percent=100, download_speed="0 KB/s", current_file="",
                     failed_files_count=len(failed), failed_list_names=names)
            msg = f"{d['downloaded_files'] + d['skipped_files']} of {len(ids)} file(s) are on the drive in {dest}"
            (bus.ok if not failed else bus.error)(msg + (f"; {len(failed)} failed" if failed else ""), tag="DOWNLOAD")
            prog.set(message=msg)
    except Exception as e:  # noqa: BLE001
        log.warning("drive download stopped: %s", mask(e))
        why = "The USB drive was removed or stopped answering. Connect it again and start the download again." if not ctx.usb.present() else mask(e)
        prog.set(status="error", message=f"Download stopped: {why}", download_speed="0 KB/s")
        bus.error(f"Download stopped: {why}", tag="DOWNLOAD")


# =============================================================================== USB drive
def _usb_roots(cfg):
    base = os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME)
    roots = [base]
    custom = config.usb_recordings_path(cfg)
    root = os.path.realpath(config.USB_ROOT)
    c = os.path.realpath(custom)
    if (c == root or c.startswith(root + os.sep)) and not (c + os.sep).startswith(os.path.realpath(base) + os.sep):
        roots.append(custom)
    return roots


def _enc(rel):
    return base64.urlsafe_b64encode(rel.encode("utf-8")).decode("ascii").rstrip("=")


def _dec(token):
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    root = os.path.realpath(config.USB_ROOT)
    path = os.path.realpath(os.path.join(root, raw))
    if not path.startswith(root + os.sep) or not os.path.isfile(path) or not path.lower().endswith(VIDEO_EXT):
        return None
    return path


def usb_scan(start, end, keys):
    entries, seen, truncated = [], set(), False
    root = os.path.realpath(config.USB_ROOT)
    for base in _usb_roots(ctx.cfg.get()):
        base_depth = base.rstrip("/").count("/")
        for dirpath, dirnames, filenames in os.walk(base):
            if dirpath.rstrip("/").count("/") - base_depth >= MAX_WALK_DEPTH:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if fn.startswith(".") or not fn.lower().endswith(VIDEO_EXT):
                    continue
                path = os.path.realpath(os.path.join(dirpath, fn))
                if path in seen or not path.startswith(root + os.sep):
                    continue
                seen.add(path)
                try:
                    size = os.path.getsize(path)
                    info = dl.parse_recording(fn) or _info_from_mtime(path)
                except OSError:
                    continue
                if not dl.matches(info, start, end, keys):
                    continue
                if len(entries) >= MAX_USB_FILES:
                    truncated = True
                    break
                entries.append({"id": _enc(os.path.relpath(path, root)), "name": fn, "bytes": size, "info": info})
            if truncated:
                break
    return entries, truncated


THUMB_DIR = os.path.join(config.TMP_DIR, "usb-thumbs")


def usb_thumb(path, width=320):
    """A small JPEG of one video of the USB drive (made with ffmpeg, kept in RAM). Returns the file or None."""
    import hashlib
    import subprocess
    st = os.stat(path)
    out = os.path.join(THUMB_DIR, hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime}|{width}".encode()).hexdigest()[:20] + ".jpg")
    if os.path.exists(out):
        return out
    os.makedirs(THUMB_DIR, exist_ok=True)
    old = sorted((os.path.join(THUMB_DIR, f) for f in os.listdir(THUMB_DIR)), key=os.path.getmtime)
    for f in old[:-300]:                                    # a few hundred small pictures at most
        try:
            os.remove(f)
        except OSError:
            pass
    for seek in ("2", "0"):
        try:
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", seek, "-i", path, "-frames:v", "1",
                            "-vf", f"scale={width}:-2", "-q:v", "3" if width > 320 else "6", "-y", out],
                           timeout=30, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.path.getsize(out) > 0:
                return out
        except (subprocess.SubprocessError, OSError):
            continue
    return None


class _Lease:
    """Keeps the USB drive awake while a video is played or downloaded, and lets it sleep a little later.
    (A player asks for the file in many small pieces, so the drive must not go to sleep between them.)"""
    HOLD = 60

    def __init__(self):
        self._lock = threading.Lock()
        self._cm = None
        self._active = 0
        self._until = 0.0
        self._timer = None

    def begin(self):
        with self._lock:
            self._active += 1
            self._until = time.time() + self.HOLD
            if self._cm is None:
                self._cm = ctx.usb.session()
                self._cm.__enter__()
            if self._timer is None:
                self._timer = threading.Thread(target=self._watch, daemon=True, name="usb-lease")
                self._timer.start()

    def end(self):
        with self._lock:
            self._active = max(0, self._active - 1)
            self._until = time.time() + self.HOLD

    def _watch(self):
        while True:
            time.sleep(3)
            with self._lock:
                if self._active == 0 and time.time() >= self._until:
                    cm, self._cm, self._timer = self._cm, None, None
                    break
        if cm is not None:
            try:
                cm.__exit__(None, None, None)           # the drive goes to sleep now
            except Exception:  # noqa: BLE001
                log.exception("could not close the USB session")


lease = _Lease()


# =============================================================================== routes
def register(app):
    def body():
        return request.get_json(force=True, silent=True) or {}

    # -- Google Drive --------------------------------------------------------------
    @app.get("/api/gd/status")
    def gd_status():
        configured, working, error = _drive_state()
        return jsonify({"ok": True, "internet": dl._internet(), "configured": configured, "working": working,
                        "error": error, "download": dl.prog.get(), "default_path": drive_default_path(),
                        "path": _drive_saved_path(), "usb_present": bool(ctx.usb.present()),
                        "usb_root": config.USB_ROOT, "gdrive": _public_gdrive()})

    @app.get("/api/gd/thumb/<fid>")
    def gd_thumb(fid):
        meta = _drive["files"].get(fid)
        if not meta or not meta.get("thumb"):
            return Response(status=404)
        try:
            link = meta["thumb"].split("=s")[0] + ("=s1024" if request.args.get("big") else "=s320")
            r = requests.get(link, headers={"Authorization": f"Bearer {gdrive.tokens.get(_gd())}"}, timeout=15)
            if r.status_code != 200 or not r.content:
                return Response(status=404)
        except (requests.RequestException, gdrive.DriveError):
            return Response(status=404)
        resp = Response(r.content, mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp

    @app.post("/api/gd/scan")
    def gd_scan():
        d = body()
        if not drive_configured():
            return _err("Google Drive is not configured. Set it up in Camera Setup, Recording Config, Cloud Upload.")
        start, end, keys = _filters(d)
        entries, truncated = drive_scan(start, end, keys)
        return _entries_to_response(entries, truncated, "Google Drive")

    @app.post("/api/gd/download")
    def gd_download():
        d = body()
        ids = [str(i) for i in (d.get("ids") or [])]
        if not ids:
            return _err("Select at least one file.")
        if dl.prog.get()["status"] == "downloading":
            return _err("A download is already running.", 409)
        dest = dl.clean_dest(d.get("download_path") or drive_default_path())
        if not ctx.usb.present():
            return _err("The USB drive was not found. Recordings are saved on the USB drive, so connect it first and press Start downloading again.")
        if any(i not in _drive["files"] for i in ids):
            return _err("The list is out of date. Scan the files again.")
        atomic_write_json(DRIVE_SETTINGS, {"download_path": dest})
        dl.prog.reset()
        dl.prog.set(status="downloading", total_files=len(ids), saved_to=dest)
        bus.info(f"Download Recording: downloading {len(ids)} file(s) from Google Drive to {dest}", tag="DOWNLOAD")
        threading.Thread(target=_drive_worker, args=(ids, dest), daemon=True, name="gd-download").start()
        return jsonify({"ok": True})

    # -- USB drive -----------------------------------------------------------------
    @app.get("/api/usb/status")
    def usb_status():
        return jsonify({"ok": True, "present": bool(ctx.usb.present())})

    @app.post("/api/usb/scan")
    def usb_scan_route():
        start, end, keys = _filters(body())
        if not ctx.usb.present():
            return _err("The USB drive was not found. Connect it and try again.")
        with ctx.usb.session():                         # the drive is woken for the scan and sleeps afterwards
            entries, truncated = usb_scan(start, end, keys)
        return _entries_to_response(entries, truncated, "USB")

    @app.get("/api/usb/thumb/<token>")
    def usb_thumb_route(token):
        path = _dec(token)
        if not path:
            return Response(status=404)
        lease.begin()
        try:
            out = usb_thumb(path, 1280 if request.args.get("big") else 320)
        finally:
            lease.end()
        if not out:
            return Response(status=404)
        resp = send_file(out, mimetype="image/jpeg", max_age=86400)
        return resp

    @app.get("/api/usb/file/<token>")
    def usb_file(token):
        path = _dec(token)
        if not path:
            return _err("File not found.", 404)
        download = request.args.get("dl") == "1"
        lease.begin()
        try:
            resp = send_file(path, mimetype=MIME.get(os.path.splitext(path)[1].lower(), "application/octet-stream"),
                             conditional=True, as_attachment=download, download_name=os.path.basename(path),
                             max_age=0)
        except Exception:
            lease.end()
            raise
        resp.call_on_close(lease.end)
        return resp
