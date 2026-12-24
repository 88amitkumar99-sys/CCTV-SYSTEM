"""Update the panel from GitHub: download the repository zip, install the `app/` folder into /data/code and restart.

The image always keeps its own copy of the code in /srv/app. run_app.py puts /data/code in front of it when it exists,
so an update never needs docker build. "Use original version" just deletes /data/code.
"""
import json
import logging
import os
import shutil
import signal
import threading
import time
import zipfile

import requests

from . import config

log = logging.getLogger("update")

REPO = os.environ.get("UPDATE_REPO", "88amitkumar99-sys/CCTV-SYSTEM")
BRANCH = os.environ.get("UPDATE_BRANCH", "main")
CODE_DIR = os.path.join(config.DATA_DIR, "code")
WORK_DIR = os.path.join(config.DATA_DIR, "update")
VERSION_PATH = os.path.join(CODE_DIR, "version.json")
IMAGE_REQS = os.environ.get("IMAGE_REQUIREMENTS", "/srv/requirements.txt")

_lock = threading.Lock()
_state = {"phase": "idle", "percent": 0, "downloaded": 0, "total": 0, "message": "", "needs_rebuild": False}


def state():
    with _lock:
        return dict(_state)


def _set(**kw):
    with _lock:
        _state.update(kw)


def installed():
    """{"sha", "date", "message"} of the installed update, or None while the image's own code runs."""
    try:
        with open(VERSION_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


_cache = {"t": 0.0, "v": None}


def _latest_atom():
    """Newest commit from the public commits feed (github.com, not the API: no 60-per-hour limit)."""
    import re
    import xml.etree.ElementTree as ET
    r = requests.get(f"https://github.com/{REPO}/commits/{BRANCH}.atom", timeout=15, headers={"User-Agent": "CCTV-SYSTEM"})
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    e = ET.fromstring(r.content).find("a:entry", ns)
    if e is None:
        raise RuntimeError("no commits found")
    m = re.search(r"([0-9a-f]{40})", e.findtext("a:id", "", ns))
    if not m:
        raise RuntimeError("no commit id in the feed")
    return {"sha": m.group(1), "date": e.findtext("a:updated", "", ns), "message": (e.findtext("a:title", "", ns) or "").strip()}


def _latest_api():
    r = requests.get(f"https://api.github.com/repos/{REPO}/commits/{BRANCH}", timeout=15,
                     headers={"Accept": "application/vnd.github+json", "User-Agent": "CCTV-SYSTEM"})
    r.raise_for_status()
    j = r.json()
    c = j.get("commit") or {}
    return {"sha": j.get("sha", ""), "date": ((c.get("committer") or {}).get("date") or ""),
            "message": (c.get("message") or "").splitlines()[0] if c.get("message") else ""}


def latest(force=False):
    """Newest commit of the branch on GitHub: {"sha", "date", "message"}. Remembered for 2 minutes."""
    if not force and _cache["v"] and time.time() - _cache["t"] < 120:
        return _cache["v"]
    errors = []
    for fn in (_latest_atom, _latest_api):
        try:
            v = fn()
            _cache.update(t=time.time(), v=v)
            return v
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if code == 404:
                raise RuntimeError(f"The repository {REPO} (branch {BRANCH}) was not found on GitHub. Is it public?")
            errors.append(code)
        except Exception as e:
            errors.append(str(e))
    if any(c in (403, 429) for c in errors):
        raise RuntimeError("GitHub says there were too many requests from this network. Wait a few minutes and try again")
    raise RuntimeError("GitHub could not be reached. Check the internet connection of the device")


def _read_reqs(text):
    return sorted(x.strip().lower() for x in text.splitlines() if x.strip() and not x.startswith("#"))


def install_zip(zip_path, info):
    """Check the downloaded zip and put its app/ folder into CODE_DIR. Returns True when requirements.txt changed."""
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        root = names[0].split("/")[0] + "/" if names else ""
        for need in ("app/__init__.py", "app/main.py", "app/web.py"):
            if root + need not in names:
                raise RuntimeError("The download is not a CCTV-SYSTEM release (app files are missing)")
        new = CODE_DIR + ".new"
        shutil.rmtree(new, ignore_errors=True)
        os.makedirs(new)
        count = 0
        for n in names:
            if not n.startswith(root + "app/") or n.endswith("/"):
                continue
            rel = n[len(root):]
            dest = os.path.realpath(os.path.join(new, rel))
            if not dest.startswith(os.path.realpath(new) + os.sep):
                raise RuntimeError("The download contains an unsafe file path")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(n) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
            if count % 10 == 0:
                _set(percent=min(90, 10 + count // 2))
        rebuild = False
        if root + "requirements.txt" in names and os.path.exists(IMAGE_REQS):
            try:
                with open(IMAGE_REQS) as f:
                    rebuild = _read_reqs(f.read()) != _read_reqs(z.read(root + "requirements.txt").decode("utf-8", "replace"))
            except OSError:
                pass
    _set(percent=92, message="Checking the new files")
    for d, _dirs, files in os.walk(new):
        for fn in files:
            if fn.endswith(".py"):
                with open(os.path.join(d, fn), "rb") as f:
                    compile(f.read(), os.path.join(d, fn), "exec")      # SyntaxError = broken download, nothing is replaced
    with open(os.path.join(new, "version.json"), "w") as f:
        json.dump(info, f)
    old = CODE_DIR + ".old"
    shutil.rmtree(old, ignore_errors=True)
    if os.path.isdir(CODE_DIR):
        os.rename(CODE_DIR, old)
    os.rename(new, CODE_DIR)
    shutil.rmtree(old, ignore_errors=True)
    return rebuild


def mark_go_home():
    try:
        with open(config.GO_HOME_PATH, "w") as f:
            f.write(str(time.time()))
    except OSError:
        pass


def restart_soon(delay=4.0):
    """Graceful stop (saves RAM recordings first); Docker's restart policy starts the container again."""
    mark_go_home()                      # after the restart the browser (even one with old page code) is sent to Home

    def go():
        time.sleep(delay)
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=go, daemon=True).start()


def _run_update():
    zip_path = os.path.join(WORK_DIR, "new.zip")
    try:
        _set(phase="downloading", percent=0, downloaded=0, total=0, message="Looking up the newest version", needs_rebuild=False)
        info = latest(force=True)
        os.makedirs(WORK_DIR, exist_ok=True)
        _set(message="Downloading")
        url = f"https://github.com/{REPO}/archive/refs/heads/{BRANCH}.zip"
        with requests.get(url, stream=True, timeout=30, headers={"User-Agent": "CCTV-SYSTEM"}) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            _set(total=total)
            with open(zip_path, "wb") as f:
                for chunk in r.iter_content(65536):
                    f.write(chunk)
                    done += len(chunk)
                    _set(downloaded=done, percent=int(done * 100 / total) if total else 0)
        _set(phase="installing", percent=5, message="Installing")
        rebuild = install_zip(zip_path, info)
        _set(phase="restarting", percent=100,
             message="Updated. CCTV-SYSTEM restarts now (about 30 seconds)", needs_rebuild=rebuild)
        log.info("Updated to %s", info["sha"][:7])
        restart_soon()
    except Exception as e:
        log.exception("Update failed")
        _set(phase="error", message=f"Update failed: {e}")
    finally:
        try:
            os.remove(zip_path)
        except OSError:
            pass


def start():
    with _lock:
        if _state["phase"] in ("downloading", "installing", "restarting"):
            return False
        _state.update(phase="downloading", percent=0, downloaded=0, total=0, message="Starting")
    threading.Thread(target=_run_update, daemon=True, name="update").start()
    return True


def revert():
    """Back to the code inside the image."""
    shutil.rmtree(CODE_DIR, ignore_errors=True)
    _set(phase="restarting", percent=100, message="Back to the original version. CCTV-SYSTEM restarts now")
    restart_soon()
