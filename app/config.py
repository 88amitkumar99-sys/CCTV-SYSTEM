"""Paths, constants and the persistent configuration store (JSON file on the SD card / data volume)."""
import copy
import os
import threading
import uuid

from .util import atomic_write_json, read_json

APP_NAME = "CCTV-SYSTEM"
PORT = int(os.environ.get("PORT", "200"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
RAM_BASE = os.environ.get("RAM_DIR", "/ram")
USB_ROOT = os.environ.get("USB_ROOT", "/mnt/usb")

RAM_ROOT = os.path.join(RAM_BASE, APP_NAME)          # RAM:/CCTV-SYSTEM
LIVE_DIR = os.path.join(RAM_ROOT, "LIVE")            # files that are being recorded right now
PENDING_DIR = os.path.join(RAM_ROOT, "PENDING")      # finished files waiting for upload
TMP_DIR = os.path.join(RAM_ROOT, "TMP")              # scratch space (thumbnails etc.)

CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "cctv.db")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
RAM_SIZE_PATH = os.path.join(DATA_DIR, "ram_mb")                # RAM disk size (MB) used by boot.sh / run.sh at the next boot
GO_HOME_PATH = os.path.join(DATA_DIR, "go_home")                 # written before a restart: the next Setup / Update page visit is sent to Home once
RESTART_REQ_PATH = os.path.join(DATA_DIR, "restart_request2")    # the host helper (boot.sh) applies the RAM size and restarts this container
RAM_MB_MIN, RAM_MB_MAX, RAM_MB_DEFAULT = 128, 4096, 400
USB_FLAG_PATH = os.path.join(DATA_DIR, "usb_pending.json")
ALERT_QUEUE_PATH = os.path.join(DATA_DIR, "alerts_queue.json")
CRASH_PATH = os.path.join(DATA_DIR, "last_crash.json")
AUTH_PATH = os.path.join(DATA_DIR, "auth.json")            # panel password (salted hash) + session length
DOWNLOADER_PATH = os.path.join(DATA_DIR, "downloader.json")  # Telegram downloader settings
DOWNLOADER_SESSION = os.path.join(DATA_DIR, "tg_downloader") # Telethon session file (".session" is added)

# USB layout:  <usb>/CCTV-SYSTEM/{recording, Pending for upload, Failed}
USB_APP_DIRNAME = APP_NAME
USB_PENDING_DIRNAME = "Pending for upload"
USB_BUFFER_DIRNAME = "Recording buffer"      # "Record first to USB": <usb>/CCTV-SYSTEM/Recording buffer/{LIVE,PENDING}
USB_RECORDINGS_DIRNAME = "recording"

# Behaviour constants (taken from the requirement document)
CAMERA_OFFLINE_ALERT_SEC = 120          # camera offline for 2 minutes -> alert
USB_PENDING_CHECK_SEC = 30 * 60         # read the "pending on USB" flag every 30 minutes
USB_FULL_SCAN_SEC = 3 * 60 * 60         # wake the drive and scan it every 3 hours
SLOW_SPEED_BPS = 30 * 1024              # "slow" upload: below 30 KB/s
SLOW_PENDING_FILES = 4                  # 4 files waiting in RAM while uploading slowly
SLOW_CHECK1_SEC = 5 * 60                # first progress sample
SLOW_CHECK2_SEC = 10 * 60               # second progress sample
SLOW_MIN_GAIN_PERCENT = 10.0            # less than 10 % gained between samples -> cancel
SLOW_EXTRA_SEC = 10 * 60                # otherwise give 10 more minutes
HEARTBEAT_SEC = 60                      # power-cut detection heartbeat (tiny write on SD card)
RAM_HIGH_WATER = 0.90                   # evict oldest pending file when RAM is more than 90 % full

DEFAULT_CONFIG = {
    "version": 1,
    "first_run_done": False,
    "cameras": [],
    "recording": {
        "duration_mode": "15",           # "15" | "30" | "custom"
        "duration_custom_min": 0,
        "split_mode": "default",         # "default" (46 MB) | "custom"
        "split_custom_mb": 0,
        "save_mode": "cloud",            # "usb" | "cloud"
        "usb_path_mode": "default",      # "default" | "custom"
        "usb_custom_path": "",
        "cloud_provider": "telegram",    # "telegram" | "gdrive"
        "schedule": {"enabled": False, "days": [0, 1, 2, 3, 4, 5, 6], "start": "08:00", "end": "20:00"},   # all cameras record only in this window
        "usb_cleanup": {"enabled": False, "days": 30, "max_percent": 0},   # auto delete old recordings on the USB drive
        "telegram_large": False,         # files over 50 MB go through the Telegram user account (up to 2 GB)
        "record_to": "ram",              # "ram" | "usb": where the live recording is written first
        "compress": False,               # re-encode the video to make the files smaller
        "compress_level": "light",       # "light" | "medium" | "strong"
    },
    "telegram": {"bot_name": "", "bot_token": "", "chat_id": ""},
    "gdrive": {
        "client_id": "",
        "client_secret": "",
        "folder_name": "CCTV-SYSTEM",
        "per_camera_folders": True,
        "refresh_token": "",
        "account": "",
        "folder_ids": {},
    },
}

DEFAULT_SPLIT_MB = 46


def _merge(defaults, data):
    out = copy.deepcopy(defaults)
    if isinstance(data, dict):
        for k, v in data.items():
            if k in out and isinstance(out[k], dict) and isinstance(v, dict) and k != "folder_ids":
                out[k] = _merge(out[k], v)
            else:
                out[k] = v
    return out


class ConfigStore:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._data = _merge(DEFAULT_CONFIG, read_json(path, {}))

    # -- generic -----------------------------------------------------------
    def get(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, fn):
        """Run fn(data) on the live config, then save it atomically."""
        with self._lock:
            fn(self._data)
            atomic_write_json(self.path, self._data)
            return copy.deepcopy(self._data)

    def save(self):
        with self._lock:
            atomic_write_json(self.path, self._data)

    # -- cameras -----------------------------------------------------------
    def cameras(self):
        return self.get()["cameras"]

    def camera(self, cam_id):
        for c in self.get()["cameras"]:
            if c["id"] == cam_id:
                return c
        return None

    @staticmethod
    def new_camera_id():
        return uuid.uuid4().hex[:8]


# -- derived values --------------------------------------------------------
def duration_seconds(cfg):
    r = cfg["recording"]
    if r["duration_mode"] == "30":
        return 30 * 60
    if r["duration_mode"] == "custom":
        return int(max(1, min(720, int(r["duration_custom_min"])))) * 60
    return 15 * 60


def clean_schedule(d):
    """Camera schedule: {"enabled", "days": [0..6, Monday = 0], "start": "HH:MM", "end": "HH:MM"}."""
    d = d or {}
    days = sorted({int(x) for x in (d.get("days") or []) if str(x).isdigit() and 0 <= int(x) <= 6})
    out = {"enabled": bool(d.get("enabled")), "days": days or list(range(7)),
           "start": str(d.get("start") or "00:00"), "end": str(d.get("end") or "23:59")}
    for k in ("start", "end"):
        try:
            h, m = out[k].split(":")
            if not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
                raise ValueError
            out[k] = f"{int(h):02d}:{int(m):02d}"
        except (ValueError, AttributeError):
            raise ValueError("Schedule times must look like 08:30")
    return out


def cam_schedule(cam, cfg=None):
    """Recording schedule that applies to a camera: the one in Recording Config (same for all cameras)."""
    if cfg is not None:
        s = (cfg.get("recording") or {}).get("schedule")
        if s is not None:
            return s
    return cam.get("schedule")


def clean_usb_cleanup(d):
    d = d or {}
    try:
        days = int(30 if d.get("days") in (None, "") else d.get("days"))
        pct = int(0 if d.get("max_percent") in (None, "") else d.get("max_percent"))
    except (TypeError, ValueError):
        raise ValueError("Auto delete: please enter whole numbers")
    if not 1 <= days <= 3650:
        raise ValueError("Auto delete: keep between 1 and 3650 days")
    if not 0 <= pct <= 95 or 0 < pct < 30:
        raise ValueError("Auto delete: the USB 'full' limit must be 0 (off) or between 30 and 95 %")
    return {"enabled": bool(d.get("enabled")), "days": days, "max_percent": pct}


def in_schedule(s, at=None):
    """True when recording is allowed right now. `s` is the schedule of Recording Config (none / off = always)."""
    import datetime
    s = s or {}
    if not s.get("enabled"):
        return True
    at = at or datetime.datetime.now()
    days = s.get("days") or list(range(7))
    cur = at.strftime("%H:%M")
    start, end = s.get("start", "00:00"), s.get("end", "23:59")
    if start == end:
        return at.weekday() in days
    if start < end:
        return at.weekday() in days and start <= cur < end
    # overnight window, e.g. 22:00 - 06:00: the evening belongs to the day it started on
    return (at.weekday() in days and cur >= start) or (((at.weekday() - 1) % 7) in days and cur < end)


TELEGRAM_LARGE_MB = 1900             # files up to this size go through the user account (Telegram limit: 2 GB)


def telegram_large(cfg):
    r = cfg["recording"]
    return r.get("save_mode") == "cloud" and r.get("cloud_provider") == "telegram" and bool(r.get("telegram_large"))


def split_bytes(cfg):
    if telegram_large(cfg):
        return TELEGRAM_LARGE_MB * 1024 * 1024
    return _split_bytes_bot(cfg)


def _split_bytes_bot(cfg):
    r = cfg["recording"]
    mb = DEFAULT_SPLIT_MB
    if r["split_mode"] == "custom":
        mb = max(5, min(49, int(r["split_custom_mb"])))
    return mb * 1024 * 1024


def usb_recordings_path(cfg, usb_root=USB_ROOT):
    r = cfg["recording"]
    if r["usb_path_mode"] == "custom" and r["usb_custom_path"].strip():
        return r["usb_custom_path"].strip()
    return os.path.join(usb_root, USB_APP_DIRNAME, USB_RECORDINGS_DIRNAME)


def ensure_ram_dirs():
    for d in (LIVE_DIR, PENDING_DIR, TMP_DIR):
        os.makedirs(d, exist_ok=True)
