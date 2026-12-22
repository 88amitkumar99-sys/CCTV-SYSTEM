"""Log stream shown on the Live Logs page (and printed to the container log).

Every event becomes one line in this format:

    [02:18:45-PM] [CAMERA] ✅ CAM 1: connected, recording

* a new day starts with a banner, a ruler line separates bursts of activity
* the lines are kept in a RAM ring buffer (nothing but a small SQLite row per event touches the SD card,
  and those rows are only used to refill the page after a restart)
"""
import logging
import re
import threading
import time
from collections import deque

from . import db
from .util import mask

SEPARATOR_GAP_SEC = 5          # a ruler line is drawn when nothing was logged for this long
RULER = "=" * 100

_LEVEL_ICON = {"ok": "✅", "warn": "⚠️", "error": "❌"}
_TAG_ICON = {"CAMERA": "🎥", "UPLOAD": "📤", "USB": "💾", "HDD": "💚", "NET": "🌐", "RAM": "🧠",
             "SYSTEM": "🖥️", "ALERT": "📨", "CONFIG": "⚙️", "POWER": "💡", "FFMPEG": "🎞️", "DOWNLOAD": "📥"}


def clock12(ts):
    """02:18:45-PM"""
    d = time.localtime(ts)
    return f"{d.tm_hour % 12 or 12:02d}:{d.tm_min:02d}:{d.tm_sec:02d}-{'AM' if d.tm_hour < 12 else 'PM'}"


def guess_tag(msg):
    """Pick the [TAG] of an event from its text, so that every call site stays a one-liner."""
    m = msg.lower()
    if "settings saved" in m or m.startswith("camera '") or "google drive is connected" in m:
        return "CONFIG"
    if "internet" in m:
        return "NET"
    if "upload" in m or "telegram" in m or "google drive" in m:
        return "UPLOAD"
    if "usb" in m:
        return "USB"
    if re.search(r"\bram\b", m):
        return "RAM"
    if any(w in m for w in ("shutdown", "power cut", "crash", "started", "stopped", "clock", "internal error",
                            "is running")):
        return "SYSTEM"
    if any(w in m for w in ("recording", "online", "offline", "camera", "stream", "connect", "video", "cam ")):
        return "CAMERA"
    return "SYSTEM"


class _Bus:
    def __init__(self):
        self._buf = deque(maxlen=5000)
        self._id = 0
        self._lock = threading.Lock()
        self._day = None
        self._last_ts = 0.0

    # -- internal ----------------------------------------------------------
    def _push(self, ts, kind, tag, level, text):
        self._id += 1
        self._buf.append({"id": self._id, "ts": ts, "kind": kind, "tag": tag, "level": level, "text": text})

    def _add(self, tag, level, msg, ts=None):
        ts = ts or time.time()
        with self._lock:
            day = time.strftime("%Y-%m-%d", time.localtime(ts))
            if day != self._day:
                self._day = day
                self._push(ts, "head", "", "info", f"{'=' * 60}\n📅 {day} - START OF DAY LOGS\n{'=' * 60}")
            elif self._last_ts and ts - self._last_ts >= SEPARATOR_GAP_SEC:
                self._push(ts, "sep", "", "info", RULER)
            icon = _LEVEL_ICON.get(level) or _TAG_ICON.get(tag, "")
            body = f"{icon} {msg}" if icon else msg
            self._push(ts, "line", tag, level, f"[{clock12(ts)}] [{tag}] {body}")
            self._last_ts = ts

    # -- events (one line + a small SQLite row) ------------------------------
    def log(self, level, msg, tag=None):
        msg = mask(msg)
        tag = tag or guess_tag(msg)
        try:
            db.add_log(level, msg, tag)
        except Exception:  # noqa: BLE001  (logging must never crash the app)
            logging.getLogger("logbus").exception("could not store log line")
        self._add(tag, level, msg)

    def info(self, msg, tag=None):
        self.log("info", msg, tag)

    def warn(self, msg, tag=None):
        self.log("warn", msg, tag)

    def error(self, msg, tag=None):
        self.log("error", msg, tag)

    def ok(self, msg, tag=None):
        self.log("ok", msg, tag)

    # -- technical lines (ffmpeg output, progress bars, python warnings): RAM only ------
    def raw(self, source, line, tag=None, level=None):
        line = mask(str(line).rstrip())
        if not line:
            return
        if tag is None:
            if source.startswith("ffmpeg"):
                tag = "FFMPEG"
            elif source.startswith("rec"):
                tag = "CAMERA"
            else:
                tag = source.upper() if source.isupper() else "SYSTEM"
        if level is None:
            low = line.lower()
            level = "error" if any(w in low for w in ("error", "failed", "refused", "unreachable", "timed out",
                                                      "no route", "not found", "invalid")) else "info"
        icon = _LEVEL_ICON.get(level, "")
        self._add(tag, level, f"{icon} {line}" if icon and tag == "FFMPEG" else line)

    def preload(self, rows):
        """Refill the page with the events of the previous run (rows come from SQLite)."""
        for r in rows:
            try:
                msg = r["msg"]
                tag = r.get("tag") or guess_tag(msg)
                self._add(tag, r["level"], msg, ts=r["ts"])
            except Exception:  # noqa: BLE001
                continue

    # -- reading -----------------------------------------------------------
    def since(self, since_id=0, limit=800):
        with self._lock:
            items = [r for r in self._buf if r["id"] > since_id]
        return items[-limit:]

    def text(self):
        """The whole buffer as plain text (for the download button)."""
        with self._lock:
            return "\n".join(r["text"] for r in self._buf) + "\n"

    # kept for older callers
    raw_since = since


bus = _Bus()


class RawLogHandler(logging.Handler):
    """Python warnings / errors of every module also end up on the page."""

    def emit(self, record):
        if record.levelno < logging.WARNING:
            return
        try:
            level = "error" if record.levelno >= logging.ERROR else "warn"
            bus.raw(record.name, f"{record.name}: {record.getMessage()}", tag="SYSTEM", level=level)
        except Exception:  # noqa: BLE001
            pass


def install_logging():
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(RawLogHandler())
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logging.getLogger("waitress").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
