"""Diagnostics: readable ffmpeg messages, camera ping status and the shutdown journal (cambot style)."""
import os
import re
import shutil
import subprocess
from urllib.parse import urlparse

from . import config
from .util import mask, now

# (substring list, level, text) - first match wins
_FF_MAP = [
    (("connection refused",), "error", "🔌 Camera connection refused (check IP / port, RTSP may be disabled)"),
    (("timed out", "timeout", "connection timed out"), "error", "⏱️ Camera connection timed out"),
    (("network is unreachable", "no route to host", "unreachable"), "error", "🌐 Network unreachable (camera not on the network)"),
    (("401 unauthorized", "unauthorized"), "error", "🔑 Wrong username or password (401)"),
    (("404 not found", "server returned 404"), "error", "🔎 Stream path not found (404)"),
    (("invalid data found",), "warn", "Invalid data - RTSP stream issue"),
    (("decoder", "codec not found", "unknown codec", "could not find codec"), "error", "Codec problem in the camera stream"),
    (("end of file", "eof"), "warn", "📷 Camera stream closed (EOF)"),
    (("connection reset", "broken pipe"), "warn", "🔁 Camera connection reset"),
]


def ffmpeg_message(line):
    """Return (level, text) for an ffmpeg stderr line. Unknown lines become '⚠️ <line>'."""
    clean = mask(str(line)).strip()
    low = clean.lower()
    for keys, level, text in _FF_MAP:
        if any(k in low for k in keys):
            return level, text
    return "warn", clean[:200]


_NOISE = re.compile(r"^(\s*$|\[?(?:rtsp|h264|hevc|aac|mpegts|segment)[^\]]*\]?\s*(?:Last message repeated|"
                    r"RTP: missed|max delay|Non-monotonous|pts has no value|Packet corrupt|Too many packets))", re.I)


def is_problem_line(line):
    low = line.lower()
    return any(k in low for keys, _, _ in _FF_MAP for k in keys) or "error" in low


def host_of(url):
    try:
        return urlparse(url).hostname or ""
    except ValueError:
        return ""


def ping_status(host, timeout=2):
    """'🟢 Ping OK (12 ms)' / '🔴 No ping reply' / '❔ ping tool missing'."""
    if not host:
        return "❔ no camera address"
    exe = shutil.which("ping")
    if not exe:
        return "❔ ping tool missing"
    try:
        r = subprocess.run([exe, "-c", "2", "-W", str(timeout), host], capture_output=True, text=True,
                           timeout=timeout * 2 + 4)
    except (subprocess.TimeoutExpired, OSError):
        return "🔴 No ping reply"
    if r.returncode == 0:
        m = re.search(r"=\s*[\d.]+/([\d.]+)/", r.stdout)
        return f"🟢 Ping OK ({float(m.group(1)):.0f} ms)" if m else "🟢 Ping OK"
    return "🔴 No ping reply (camera off, unplugged or wrong IP)"


# ------------------------------------------------------------------ shutdown journal
JOURNAL_PATH = os.path.join(config.DATA_DIR, "shutdown_journal.log")


def j_write(kind, *parts):
    """Append one fsynced line: KIND|a|b ..."""
    try:
        with open(JOURNAL_PATH, "a", encoding="utf-8") as f:
            f.write("|".join([kind, *[str(p).replace("|", "/").replace("\n", " ") for p in parts]]) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass


def j_reset():
    try:
        os.remove(JOURNAL_PATH)
    except OSError:
        pass


def j_read():
    try:
        with open(JOURNAL_PATH, encoding="utf-8") as f:
            return [l.rstrip("\n").split("|") for l in f if l.strip()]
    except OSError:
        return []


def journal_summary():
    """Describe how far the previous shutdown backup got. Returns (finished, [lines]) or None if no journal."""
    rows = j_read()
    if not rows:
        return None
    done = any(r[0] == "DONE" for r in rows)
    saved = [r for r in rows if r[0] == "SAVED"]
    failed = [r for r in rows if r[0] == "FAILED"]
    open_ = {r[1] for r in rows if r[0] == "SAVING" and len(r) > 1} - {r[1] for r in rows if r[0] in ("SAVED", "FAILED") and len(r) > 1}
    lines = [f"💾 {len(saved)} file(s) saved", ]
    if failed:
        lines.append(f"❌ {len(failed)} file(s) could not be saved")
    if open_:
        lines.append(f"⚠️ Interrupted while saving: {', '.join(sorted(open_))}")
    lines.append("✅ Shutdown backup finished" if done else "⚠️ Shutdown backup did NOT finish (power was cut during shutdown)")
    return done, lines
