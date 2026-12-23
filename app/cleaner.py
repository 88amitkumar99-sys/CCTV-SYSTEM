"""Auto delete of old recordings on the USB drive (Recording Config > "Auto delete old recordings")."""
import logging
import os
import shutil

from . import config, ctx
from .logbus import bus
from .util import Worker, now

log = logging.getLogger("cleaner")


def _files(root):
    out = []
    for base, _dirs, names in os.walk(root):
        for n in names:
            if n.startswith("."):
                continue
            p = os.path.join(base, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((st.st_mtime, st.st_size, p))
    return sorted(out)


def _rm(p, why):
    try:
        os.remove(p)
        bus.info(f"Auto delete: removed {os.path.basename(p)} ({why})")
        return True
    except OSError as e:
        log.warning("cannot delete %s: %s", p, e)
        return False


def clean(root, days, max_percent, at=None):
    """Delete recordings older than `days`; then, if the drive is fuller than `max_percent` (0 = off), the oldest ones.
    Returns the number of deleted files. Only files inside `root` (the recordings folder) are touched."""
    at = at or now()
    removed = 0
    files = _files(root)
    keep = []
    for mt, size, p in files:
        if mt < at - days * 86400 and _rm(p, f"older than {days} days"):
            removed += 1
        else:
            keep.append((mt, size, p))
    if max_percent:
        def used_pct():
            u = shutil.disk_usage(root)
            return 100.0 * u.used / u.total if u.total else 0
        while keep and used_pct() > max_percent:
            _mt, _size, p = keep.pop(0)
            if _rm(p, f"USB drive is more than {max_percent}% full"):
                removed += 1
    # empty camera folders
    for base, dirs, names in os.walk(root, topdown=False):
        if base != root and not dirs and not names:
            try:
                os.rmdir(base)
            except OSError:
                pass
    return removed


class UsbCleaner(Worker):
    def __init__(self):
        super().__init__("usb-cleaner", interval=1800)

    def tick(self):
        cfg = ctx.cfg.get()
        uc = cfg["recording"].get("usb_cleanup") or {}
        if not uc.get("enabled") or not ctx.usb.present():
            return
        root = config.usb_recordings_path(cfg)
        if not os.path.isdir(root):
            return
        n = clean(root, int(uc.get("days") or 30), int(uc.get("max_percent") or 0))
        if n:
            bus.info(f"Auto delete: {n} old recording(s) removed from the USB drive")
