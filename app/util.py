"""Small helpers shared by all modules (time formatting, JSON files, mounts, workers)."""
import datetime
import json
import logging
import os
import re
import subprocess
import threading
import time

log = logging.getLogger("util")


# --------------------------------------------------------------------------- time
def now():
    return time.time()


def _dt(ts):
    return datetime.datetime.fromtimestamp(ts)


def fmt_clock(ts):
    """2:15 PM"""
    d = _dt(ts)
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def fmt_dt(ts):
    """19 Nov 2026, 2:15 PM"""
    d = _dt(ts)
    return f"{d.day} {d.strftime('%b %Y')}, {fmt_clock(ts)}"


def fmt_hms(ts):
    return _dt(ts).strftime("%H:%M:%S")


def fmt_date_short(ts):
    """DD:MM:YY, used in Telegram captions."""
    return _dt(ts).strftime("%d:%m:%y")


def fmt_duration(sec):
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_speed(bps):
    return human_size(bps) + "/s"


# --------------------------------------------------------------------------- text
def safe_name(s, default="camera"):
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", (s or "").strip()).strip("._")
    return s or default


_CRED_RE = re.compile(r"(://)([^/\s:@]+):([^@\s/]+)@")
_BOT_RE = re.compile(r"(bot)(\d+):([A-Za-z0-9_-]{20,})")


def mask(text):
    """Hide passwords inside URLs and Telegram bot tokens before logging."""
    text = str(text)
    text = _CRED_RE.sub(r"\1\2:***@", text)
    text = _BOT_RE.sub(r"\1\2:***", text)
    return text


# --------------------------------------------------------------------------- files
def atomic_write_json(path, obj):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_text(path, text):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(text))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def run_cmd(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", f"{cmd[0]} not found"
    except OSError as e:
        return 126, "", str(e)


# --------------------------------------------------------------------------- mounts
def _unescape_mount(s):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo():
    """Return a list of mounts: {mount_point, fstype, source}."""
    out = []
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if "-" not in parts:
                    continue
                dash = parts.index("-")
                out.append({
                    "mount_point": _unescape_mount(parts[4]),
                    "fstype": parts[dash + 1] if len(parts) > dash + 1 else "",
                    "source": parts[dash + 2] if len(parts) > dash + 2 else "",
                })
    except OSError:
        pass
    return out


def mount_for(path):
    """Return the (top-most) mount entry that contains `path`."""
    path = os.path.realpath(path)
    best = None
    for m in parse_mountinfo():
        mp = m["mount_point"].rstrip("/") or "/"
        if path == mp or mp == "/" or path.startswith(mp + "/"):
            if best is None or len(mp) >= len(best[0]):
                best = (mp, m)
    return best[1] if best else None


def host_boot_time():
    try:
        with open("/proc/stat", "r") as f:
            for line in f:
                if line.startswith("btime"):
                    return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


# --------------------------------------------------------------------------- workers
class Worker(threading.Thread):
    """Thread that calls tick() again and again. Errors are logged, alerted and survived."""

    def __init__(self, name, interval=1.0):
        super().__init__(name=name, daemon=True)
        self.interval = interval
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self._last_crash_alert = 0.0

    def on_start(self):
        pass

    def tick(self):
        raise NotImplementedError

    def stop(self):
        self.stop_event.set()
        self.wake.set()

    def run(self):
        try:
            self.on_start()
        except Exception as e:  # noqa: BLE001
            self._crashed(e)
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                self._crashed(e)
                self.stop_event.wait(5)
            if self.stop_event.is_set():
                break
            self.wake.wait(self.interval)
            self.wake.clear()

    def _crashed(self, e):
        from . import ctx
        from .logbus import bus
        log.exception("Error in worker %s", self.name)
        bus.error(f"Internal error in '{self.name}': {mask(e)}")
        if ctx.alerts and time.time() - self._last_crash_alert > 600:
            self._last_crash_alert = time.time()
            ctx.alerts.send(f"Crash: internal error in '{self.name}': {mask(e)}", key=f"crash-{self.name}")
