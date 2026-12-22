"""USB drive handling: presence detection (never writes to the SD card by mistake), folders,
the "files are waiting on USB" flag (stored on the SD card, not in RAM) and drive sleep."""
import contextlib
import logging
import os
import re
import shutil
import stat
import threading
import time

from . import config, ctx
from .logbus import bus
from .util import Worker, atomic_write_json, fmt_dt, fmt_duration, mount_for, now, read_json, run_cmd

log = logging.getLogger("usb")

_NOT_EXTERNAL_FS = {"overlay", "tmpfs", "proc", "sysfs", "devtmpfs", "rootfs", "squashfs", "ramfs", "devpts"}
_NETWORK_FS = {"cifs", "nfs", "nfs4", "smb3", "fuse.sshfs"}
ASSUME_PRESENT = os.environ.get("CCTV_USB_ASSUME_PRESENT") == "1"      # tests only


_DISCONNECT_MARKERS = ("no such device", "no such file or directory", "open device", "device open failed",
                       "unable to detect device type", "cannot open", "permission denied", "input/output error",
                       "device not ready", "smartctl: device")


def parse_smartctl(text):
    """Turn the output of `smartctl -d sat -i -n standby <dev>` into a state."""
    low = (text or "").lower()
    if "standby" in low:                                   # "Device is in STANDBY mode, exit(2)"
        return "sleep"
    if "device model" in low or "sata version" in low or "smart support" in low:
        return "active"
    if any(m in low for m in _DISCONNECT_MARKERS):
        return "disconnected"
    return "unknown"


class Usb:
    def __init__(self):
        self._lock = threading.RLock()
        self._sessions = 0
        self._flag_lock = threading.Lock()
        self.missing_since = None
        self.missing_alerted = False
        self.last_sleep = None
        self.last_sleep_result = ""
        self._hdd_lock = threading.Lock()

    # -- paths -------------------------------------------------------------
    @property
    def root(self):
        return config.USB_ROOT

    def base_dir(self):
        return os.path.join(self.root, config.USB_APP_DIRNAME)

    def pending_dir(self):
        return os.path.join(self.base_dir(), config.USB_PENDING_DIRNAME)

    def recordings_dir(self, cfg=None):
        return config.usb_recordings_path(cfg or ctx.cfg.get(), self.root)

    # -- presence ----------------------------------------------------------
    def present(self, path=None):
        """True only when `path` really lives on an external disk (not on the SD card)."""
        path = path or self.root
        if ASSUME_PRESENT:
            return os.path.isdir(self.root)
        m = mount_for(path)
        if not m:
            return False
        fs, src = m["fstype"], m["source"]
        if fs in _NOT_EXTERNAL_FS:
            return False
        if not (src.startswith("/dev/") or fs in _NETWORK_FS):
            return False
        dm = mount_for(config.DATA_DIR)
        if dm and dm["source"] == src and fs not in _NETWORK_FS and dm["fstype"] == fs:
            return False                              # same device as the SD card / data volume
        return os.path.isdir(self.root) or fs in _NETWORK_FS

    def device(self):
        """Base disk of the USB partition, e.g. /dev/sda."""
        m = mount_for(self.root)
        if not m or not m["source"].startswith("/dev/"):
            return None
        dev = m["source"]
        base = re.sub(r"p?\d+$", "", dev) if re.search(r"(nvme|mmcblk)\d+p\d+$", dev) else re.sub(r"\d+$", "", dev)
        return base

    # -- drive power -------------------------------------------------------
    @contextlib.contextmanager
    def session(self):
        """Group several USB operations. When the last one ends the drive is put to sleep."""
        with self._lock:
            self._sessions += 1
        try:
            yield
        finally:
            with self._lock:
                self._sessions -= 1
                idle = self._sessions == 0
            if idle:
                self.sleep_drive()

    @staticmethod
    def _ensure_node(dev):
        """The container is started without --device (so it also starts when no USB drive is plugged in).
        Create the block device node on demand; needs CAP_MKNOD + a device-cgroup rule for block major 8."""
        if os.path.exists(dev):
            return True
        try:
            with open(f"/sys/class/block/{os.path.basename(dev)}/dev", "r", encoding="ascii") as f:
                major, minor = (int(x) for x in f.read().strip().split(":"))
            os.mknod(dev, 0o660 | stat.S_IFBLK, os.makedev(major, minor))
            return True
        except (OSError, ValueError) as e:
            log.warning("cannot create device node %s: %s", dev, e)
            return False

    def sleep_drive(self):
        dev = self.device()
        if not dev or ASSUME_PRESENT:
            return False
        os.sync()
        if not self._ensure_node(dev):
            self.last_sleep_result = f"device node {dev} is not available inside the container"
            return False
        for cmd in (["hdparm", "-y", dev], ["sdparm", "--command=stop", dev]):
            rc, out, err = run_cmd(cmd, timeout=20)
            if rc == 0:
                self.last_sleep, self.last_sleep_result = now(), f"{cmd[0]} ok"
                bus.info("USB drive sent to sleep (standby)")
                return True
        self.last_sleep_result = f"could not sleep {dev}: {err.strip()[:120]}"
        log.warning(self.last_sleep_result)
        return False

    def hdd_status(self):
        """Live power state of the hard drive, read WITHOUT waking it up:
              smartctl -d sat -i -n standby /dev/sda
        -> {"state": "active" | "sleep" | "disconnected" | "unknown", ...}"""
        dev = self.device() or "/dev/sda"
        with self._hdd_lock:
            if not ASSUME_PRESENT and not self.present():
                return {"state": "disconnected", "device": dev, "detail": "The USB drive is not mounted."}
            self._ensure_node(dev)
            rc, out, err = run_cmd(["smartctl", "-d", "sat", "-i", "-n", "standby", dev], timeout=20)
        if rc == 127:
            return {"state": "unknown", "device": dev,
                    "detail": "smartctl is not installed inside the container (smartmontools)."}
        text = f"{out}\n{err}"
        return {"state": parse_smartctl(text), "device": dev, "detail": text.strip()[:500]}

    # -- file helpers ------------------------------------------------------
    def copy_atomic(self, src, dest_dir, name):
        """Copy to a temp name, fsync, rename. Returns the final path."""
        os.makedirs(dest_dir, exist_ok=True)
        tmp = os.path.join(dest_dir, f".{name}.copying")
        final = os.path.join(dest_dir, name)
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
            fo.flush()
            os.fsync(fo.fileno())
        if os.path.getsize(tmp) != os.path.getsize(src):
            os.remove(tmp)
            raise OSError("copy verification failed (size mismatch)")
        os.replace(tmp, final)
        return final

    # -- "pending on USB" flag (SD card) -----------------------------------
    def _flag(self):
        return read_json(config.USB_FLAG_PATH, {"files": {}}) or {"files": {}}

    def flag_any(self):
        return bool(self._flag().get("files"))

    def flag_count(self):
        return len(self._flag().get("files", {}))

    def flag_add(self, name):
        with self._flag_lock:
            d = self._flag()
            d.setdefault("files", {})[name] = now()
            atomic_write_json(config.USB_FLAG_PATH, d)

    def flag_remove(self, name):
        with self._flag_lock:
            d = self._flag()
            if d.get("files", {}).pop(name, None) is not None:
                atomic_write_json(config.USB_FLAG_PATH, d)

    def flag_set(self, names):
        with self._flag_lock:
            d = self._flag()
            cur = d.get("files", {})
            new = {n: cur.get(n, now()) for n in names}
            if set(new) != set(cur):
                atomic_write_json(config.USB_FLAG_PATH, {"files": new})

    # -- missing / back alerts ---------------------------------------------
    def note_missing_needed(self):
        """Called when something tried to use the USB drive and it was not there."""
        if not self.missing_alerted:
            self.missing_alerted = True
            bus.error("USB drive not found")
            ctx.alerts.send("USB drive not found. Recordings are kept in RAM until the drive is connected again.",
                            key="usb-missing")

    def status(self):
        return {
            "present": self.present(),
            "pending_flag": self.flag_count(),
            "last_sleep": self.last_sleep,
            "sleep_result": self.last_sleep_result,
        }


class UsbScheduler(Worker):
    """Periodic jobs: presence alerts, 30-minute flag check, 3-hour full scan."""

    def __init__(self):
        super().__init__("usb-scheduler", interval=30)
        self.last_flag_check = 0.0
        self.last_full_scan = now()
        self._startup_done = False

    def tick(self):
        usb = ctx.usb
        present = usb.present()
        t = now()
        if not present:
            if usb.missing_since is None:
                usb.missing_since = t
            elif t - usb.missing_since >= 60 and not usb.missing_alerted:
                usb.note_missing_needed()
        else:
            if usb.missing_since is not None and usb.missing_alerted:
                bus.ok("USB drive is back")
                ctx.alerts.send(f"USB drive is back. It was missing from {fmt_dt(usb.missing_since)} to "
                                f"{fmt_dt(t)} ({fmt_duration(t - usb.missing_since)}).")
            usb.missing_since, usb.missing_alerted = None, False

        if ctx.cfg.get()["recording"]["save_mode"] != "cloud":
            return
        if not self._startup_done:
            self._startup_done = True
            if usb.flag_any():
                bus.info("Files are waiting on the USB drive - starting upload")
                ctx.uploader.request_flush(scan=False)
            self.last_flag_check = t
            return
        if t - self.last_full_scan >= config.USB_FULL_SCAN_SEC:
            self.last_full_scan = t
            self.last_flag_check = t
            bus.info("3-hour check: waking the USB drive to look for waiting files")
            ctx.uploader.request_flush(scan=True)
        elif t - self.last_flag_check >= config.USB_PENDING_CHECK_SEC:
            self.last_flag_check = t
            if usb.flag_any():
                bus.info("30-minute check: files are waiting on the USB drive")
                ctx.uploader.request_flush(scan=False)
