"""File life-cycle between recording and upload:
   LIVE (being recorded)  ->  PENDING (RAM, finished)  ->  [Telegram: MP4 + split]  ->  upload  ->  deleted
                                                         \\->  USB "Pending for upload" when upload is not possible
All recordings stay in RAM; the SD card is never used for video."""
import copy
import logging
import os
import threading
import time

from . import config, ctx, db, media
from .logbus import bus
from .util import (Worker, atomic_write_json, fmt_clock, human_size, mask, now, read_json, safe_name)

log = logging.getLogger("pipeline")

_claims = set()
_claims_lock = threading.Lock()


# ------------------------------------------------------------------ claims (avoid two threads on one file)
def claim(path):
    with _claims_lock:
        if path in _claims:
            return False
        _claims.add(path)
        return True


def release(path):
    with _claims_lock:
        _claims.discard(path)


# ------------------------------------------------------------------ items
class Item:
    def __init__(self, path, meta):
        self.path = path
        self.meta = meta

    @property
    def name(self):
        return os.path.basename(self.path)

    @property
    def size(self):
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    @property
    def fid(self):
        return self.meta.get("id") or os.path.splitext(self.name)[0]


def sidecar(path):
    return path + ".json"


def write_meta(path, meta):
    atomic_write_json(sidecar(path), meta)


def record_to_usb():
    return ctx.cfg.get()["recording"].get("record_to") == "usb"


def _buffer(sub):
    return os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME, config.USB_BUFFER_DIRNAME, sub)


def live_dir():
    """Folder the cameras write to right now: RAM, or the USB drive when "Record first to USB" is on
    (falls back to RAM while the USB drive is missing, so recording never stops)."""
    if record_to_usb() and ctx.usb.present():
        return _buffer("LIVE")
    return config.LIVE_DIR


def live_dirs():
    out = [config.LIVE_DIR]
    if os.path.isdir(_buffer("LIVE")):
        out.append(_buffer("LIVE"))
    return out


def pending_dir_for(path):
    """Finished files stay on the disk they were recorded on (a 2 GB file is never copied into RAM)."""
    return _buffer("PENDING") if os.path.abspath(path).startswith(_buffer("LIVE")) else config.PENDING_DIR


def pending_dirs():
    out = [config.PENDING_DIR]
    if os.path.isdir(_buffer("PENDING")):
        out.append(_buffer("PENDING"))
    return out


def list_pending():
    items = []
    for d in pending_dirs():
        items += list_items(d)
    return sorted(items, key=lambda i: (i.meta.get("start_ts") or 0, i.name)) if items else items


def list_items(dirpath):
    """Finished media files in a folder (hidden temp files are ignored), oldest first."""
    out = []
    try:
        names = os.listdir(dirpath)
    except OSError:
        return out
    for fn in names:
        if fn.startswith(".") or not fn.endswith((".mkv", ".mp4")):
            continue
        p = os.path.join(dirpath, fn)
        meta = read_json(sidecar(p), None)
        if not isinstance(meta, dict):
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            stem = os.path.splitext(fn)[0]
            meta = {"id": stem, "camera": stem.split("_")[0], "start_ts": mt, "end_ts": mt,
                    "part": 1, "parts": 1, "from_usb": False}
        out.append(Item(p, meta))
    out.sort(key=lambda it: (it.meta.get("start_ts", 0), it.meta.get("part", 1), it.name))
    return out


def remove_item(item):
    for p in (item.path, sidecar(item.path)):
        try:
            os.remove(p)
        except OSError:
            pass


def needs_prepare(item, cfg=None):
    """RAM / USB / Drive keep MKV files. A recording that is bigger than the split size is cut into MKV parts first."""
    cfg = cfg or ctx.cfg.get()
    if not item.name.endswith(".mkv") or "_part " in item.name:
        return False
    return item.size > config.split_bytes(cfg) * 0.93


def track(fid, msg, **fields):
    try:
        if fields:
            db.file_upsert(fid, **fields)
        db.file_event(fid, msg)
    except Exception:  # noqa: BLE001
        log.exception("tracking failed")


# ------------------------------------------------------------------ naming
def _t12(d):
    """02-18-45-PM  (12 hour clock with seconds and AM / PM, like the old cambot)"""
    return f"{d.hour % 12 or 12:02d}-{d.minute:02d}-{d.second:02d}-{'AM' if d.hour < 12 else 'PM'}"


def make_base(camera_name, start, end):
    """Cam_1_19-11-2026_02-00-00-PM_to_02-15-00-PM   (camera, date, from, to - same style as cambot)"""
    import datetime
    a, b = datetime.datetime.fromtimestamp(start), datetime.datetime.fromtimestamp(end)
    return f"{safe_name(camera_name)}_{a:%d-%m-%Y}_{_t12(a)}_to_{_t12(b)}"


def finalize_segment(cam, live_path, fid, start, end):
    """A recorder finished a file: give it its final name and queue it (still in RAM)."""
    base = make_base(cam["name"], start, end)
    pdir = pending_dir_for(live_path)
    os.makedirs(pdir, exist_ok=True)
    n = 1
    name = base + ".mkv"
    while os.path.exists(os.path.join(pdir, name)):     # same minute twice (restart): never overwrite
        n += 1
        name = f"{base}_{n}.mkv"
    final = os.path.join(pdir, name)
    try:
        if live_path.endswith(".ts"):          # left over from an older version: remux (copy, no re-encoding)
            try:
                ram_guard(extra_needed=int(os.path.getsize(live_path) * 1.1) + 8 * 1024 * 1024)
            except Exception:  # noqa: BLE001
                pass
            media.ts_to_mkv(live_path, final)
            os.remove(live_path)
        else:
            os.replace(live_path, final)       # same RAM disk: instant, no second copy of the file
    except Exception as e:  # noqa: BLE001
        track(fid, f"Could not store the recording ({e}); file deleted", status="failed")
        bus.error(f"{cam['name']}: could not store the recording - file deleted")
        try:
            os.remove(live_path)
        except OSError:
            pass
        return
    size = os.path.getsize(final)
    meta = {"id": fid, "camera": cam["name"], "camera_id": cam["id"], "start_ts": start, "end_ts": end,
            "part": 1, "parts": 1, "from_usb": False, "name": name}
    write_meta(final, meta)
    track(fid, f"Recording finished ({fmt_clock(start)} to {fmt_clock(end)}, {human_size(size)})",
          camera=cam["name"], name=name, start_ts=start, end_ts=end, size=size, status="pending")
    track(fid, "Stored on the USB drive (Recording buffer)" if pdir != config.PENDING_DIR else "Stored in RAM (PENDING folder)")
    rc = ctx.cfg.get()["recording"]
    if rc.get("compress") and rc.get("compress_level") in media.COMPRESS_NAMES:
        track(fid, f"Video was re-encoded while recording: {media.COMPRESS_NAMES[rc['compress_level']]}")
    bus.info(f"{cam['name']}: recording {fmt_clock(start)} - {fmt_clock(end)} saved ({human_size(size)})")
    if ctx.preparer:
        ctx.preparer.wake.set()
    if ctx.uploader:
        ctx.uploader.wake.set()


# ------------------------------------------------------------------ RAM accounting
def ram_stats():
    try:
        st = os.statvfs(config.RAM_BASE)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        return {"total": total, "free": free, "used": total - free}
    except OSError:
        return {"total": 0, "free": 0, "used": 0}


def ram_guard(extra_needed=0, protect=None):
    """Keep RAM from filling up: when it is nearly full, push the oldest pending file to USB
    (or, if there is no USB drive, drop it and raise an alert - recording must not stop)."""
    protect = set(protect or [])
    for _ in range(50):
        st = ram_stats()
        if not st["total"]:
            return
        used_after = (st["used"] + extra_needed) / st["total"]
        if used_after <= config.RAM_HIGH_WATER:
            return
        items = [i for i in list_items(config.PENDING_DIR) if i.path not in protect]
        if not items:
            return
        it = items[0]
        if not claim(it.path):
            return
        try:
            saved = save_item_to_usb(it, reason="RAM almost full")
            if not saved:
                bus.error(f"RAM is full and no USB drive is available - dropped {it.name}")
                ctx.alerts.send(f"RAM is full and the USB drive is not available. The oldest recording "
                                f"was deleted to keep recording alive: {it.name}", key="ram-drop", min_interval=300)
                track(it.fid, "Deleted from RAM (RAM full, no USB drive)", status="dropped")
                remove_item(it)
        finally:
            release(it.path)


# ------------------------------------------------------------------ USB moves
def save_item_to_usb(item, reason=""):
    """Move one RAM item to USB (Pending for upload, or the recordings folder in 'Save to USB' mode).
    Returns True when the file is safe on the USB drive and removed from RAM."""
    usb = ctx.usb
    cfg = ctx.cfg.get()
    to_recordings = cfg["recording"]["save_mode"] == "usb"
    dest = usb.recordings_dir(cfg) if to_recordings else usb.pending_dir()
    if not usb.present(dest if to_recordings else None):
        usb.note_missing_needed()
        return False
    if to_recordings:                                      # every camera gets its own folder: .../CAM_1/, .../CAM_2/
        dest = os.path.join(dest, safe_name(item.meta.get("camera") or "camera"))
    try:
        with usb.session():
            meta = copy.deepcopy(item.meta)
            usb.copy_atomic(item.path, dest, item.name)
            if not to_recordings:
                meta["from_usb"] = True
                atomic_write_json(os.path.join(dest, item.name + ".json"), meta)
                usb.flag_add(item.name)
    except OSError as e:
        bus.error(f"Could not write to the USB drive: {mask(e)}")
        return False
    size = item.size                      # read before the RAM copy is removed
    remove_item(item)
    if to_recordings:
        track(item.fid, f"Saved to USB: {dest} ({human_size(size)})", status="saved_usb", size=size)
        bus.ok(f"{item.name} saved to USB ({human_size(size)})")
    else:
        why = f" ({reason})" if reason else ""
        track(item.fid, f"Saved to USB 'Pending for upload'{why}; deleted from RAM", status="usb_pending")
        bus.info(f"{item.name} moved to USB 'Pending for upload'{why}")
    return True


def save_all_pending_to_usb(exclude=None, reason=""):
    """Move every file waiting in RAM to USB. Returns how many were moved."""
    exclude = set(exclude or [])
    moved = 0
    items = [i for i in list_items(config.PENDING_DIR) if i.path not in exclude]
    if not items:
        return 0
    if not ctx.usb.present():
        ctx.usb.note_missing_needed()
        return 0
    with ctx.usb.session():
        for it in items:
            if not claim(it.path):
                continue
            try:
                if save_item_to_usb(it, reason):
                    moved += 1
            finally:
                release(it.path)
    return moved


def sweep_ram_to_usb():
    """Shutdown: everything still in RAM goes to the USB drive. Returns (moved, lost)."""
    moved = lost = 0
    items = list_items(config.PENDING_DIR)
    if not items:
        return 0, 0
    if not ctx.usb.present():
        ctx.usb.note_missing_needed()
        return 0, len(items)
    with ctx.usb.session():
        for it in items:
            if claim(it.path):
                try:
                    if save_item_to_usb(it, "shutdown"):
                        moved += 1
                    else:
                        lost += 1
                finally:
                    release(it.path)
    return moved, lost


# ------------------------------------------------------------------ MP4 conversion (Telegram)
def prepare_item(item, out_dir=None, on_usb=False):
    """Split one MKV that is bigger than the split size into MKV parts (stream copy) in `out_dir`
    (default: PENDING in RAM). The big file is deleted afterwards. Returns the new items."""
    cfg = ctx.cfg.get()
    out_dir = out_dir or os.path.dirname(item.path)
    limit = config.split_bytes(cfg)
    meta = item.meta
    fid = meta.get("id") or item.fid
    base = os.path.splitext(item.name)[0]
    size = item.size
    if not on_usb:
        ram_guard(extra_needed=int(size * 1.1) + 16 * 1024 * 1024, protect=[item.path])
    hint = (meta.get("end_ts", 0) - meta.get("start_ts", 0)) or None
    track(fid, f"Splitting into MKV parts of at most {human_size(limit)} (video is copied, not re-encoded)",
          status="converting")
    parts = media.split_mkv(item.path, out_dir, base, limit, hint_duration=hint)
    n = len(parts)
    if n == 1 and parts[0] == item.path:
        return [item]
    new_items = []
    for i, p in enumerate(parts, 1):
        m = copy.deepcopy(meta)
        m.update({"part": i, "parts": n, "name": os.path.basename(p)})
        pid = fid if n == 1 else f"{fid}_p{i}"
        m["id"] = pid
        if on_usb:
            m["from_usb"] = True
        write_meta(p, m)
        psize = os.path.getsize(p)
        track(pid, f"Created part {i} of {n} from {item.name} ({human_size(psize)})",
              camera=m.get("camera"), name=os.path.basename(p), start_ts=m.get("start_ts"),
              end_ts=m.get("end_ts"), size=psize, status="usb_pending" if on_usb else "pending")
        new_items.append(Item(p, m))
        if on_usb:
            ctx.usb.flag_add(os.path.basename(p))
    track(fid, f"Split into {n} parts of at most {human_size(limit)} each", status="split")
    bus.info(f"{item.name}: split into {n} parts ({', '.join(human_size(os.path.getsize(p)) for p in parts)})")
    remove_item(item)
    if on_usb:
        ctx.usb.flag_remove(item.name)
    return new_items


class Preparer(Worker):
    """Cuts MKV files that are bigger than the split size into MKV parts."""

    def __init__(self):
        super().__init__("preparer", interval=5)
        self._fails = {}

    def tick(self):
        cfg = ctx.cfg.get()
        if ctx.shutting_down.is_set():
            return
        for item in list_pending():
            if not needs_prepare(item, cfg):
                continue
            if not claim(item.path):
                continue
            try:
                prepare_item(item)
                self._fails.pop(item.path, None)
                ctx.uploader.wake.set()
            except Exception as e:  # noqa: BLE001
                if ctx.shutting_down.is_set():
                    return
                n = self._fails[item.path] = self._fails.get(item.path, 0) + 1
                bus.error(f"Splitting {item.name} failed: {mask(e)}")
                if n >= 2:
                    self._park_failed(item, e)
            finally:
                release(item.path)
            self.wake.set()                  # look for the next one right away
            return

    def _park_failed(self, item, err):
        """Conversion keeps failing: the file is damaged or incomplete, so it is deleted from RAM
        (nothing is kept anywhere, RAM must not fill up with files that can never be uploaded)."""
        track(item.fid, f"Conversion failed: {mask(err)}; file deleted from RAM", status="failed")
        bus.error(f"{item.name} could not be converted and was deleted")
        ctx.alerts.send(f"Could not convert {item.name} to MP4, the file was deleted: {mask(err)}",
                        key=f"conv-{item.name}")
        remove_item(item)
