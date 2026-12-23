"""Upload engine: one upload at a time, pre-flight checks, slow-upload rules, USB fall-back."""
import logging
import os
import shutil
import threading
import uuid

from . import config, ctx, db, media, netmon, pipeline
from .logbus import bus
from .pipeline import Item, claim, release, track
from .providers import gdrive, telegram
from .providers.transfer import Cancelled, Transfer
from .util import (Worker, fmt_clock, fmt_date_short, fmt_duration, human_size, human_speed, mask, now)

log = logging.getLogger("uploader")

MAX_ATTEMPTS = 3
TELEGRAM_MAX = 49 * 1024 * 1024 + 700 * 1024


def build_caption(meta):
    """CAM1 2:00 AM to 2:15 AM
       05:08:26 Part 1/3          (USB-ALERT on the first line when the file came from the USB drive)"""
    lines = []
    if meta.get("from_usb"):
        lines.append("USB-ALERT")
    lines.append(f"{meta.get('camera', 'CAM')} {fmt_clock(meta['start_ts'])} to {fmt_clock(meta['end_ts'])}")
    date = fmt_date_short(meta["start_ts"])
    if meta.get("parts", 1) > 1:
        date += f" Part {meta.get('part', 1)}/{meta['parts']}"
    lines.append(date)
    return "\n".join(lines)


class SlowMonitor(threading.Thread):
    """Watches one running upload and applies the 'slow internet' rules."""

    def __init__(self, transfer, item):
        super().__init__(daemon=True, name="slow-monitor")
        self.transfer, self.item = transfer, item
        self._halt = threading.Event()
        self._mover = None

    def stop(self):
        self._halt.set()

    def _others(self):
        return [i for i in pipeline.list_pending() if i.path != self.item.path]

    def _move_others(self):
        n = pipeline.save_all_pending_to_usb(exclude=[self.item.path], reason="slow internet")
        if n:
            bus.warn(f"Upload speed is very low: {n} waiting file(s) were moved to USB and removed from RAM")

    def run(self):
        slow_since = recovered_since = p5 = p10 = None
        extended = False
        tr = self.transfer
        while not self._halt.wait(2):
            spd = tr.speed(30)
            if spd is None:
                continue
            t = now()
            if spd < config.SLOW_SPEED_BPS:
                recovered_since = None
                if slow_since is None:
                    slow_since = t
                    bus.warn(f"Upload is slow ({human_speed(spd)}) - watching it")
                # Rule A: slow + 4 (or more) files waiting in RAM -> park the waiting files on USB
                if (self._mover is None or not self._mover.is_alive()) and \
                        len(self._others()) >= config.SLOW_PENDING_FILES:
                    self._mover = threading.Thread(target=self._move_others, daemon=True)
                    self._mover.start()
                # Rule B: progress check at 5 and 10 minutes
                el = t - slow_since
                if p5 is None and el >= config.SLOW_CHECK1_SEC:
                    p5 = tr.percent()
                if p10 is None and p5 is not None and el >= config.SLOW_CHECK2_SEC:
                    p10 = tr.percent()
                    gain = p10 - p5
                    if gain < config.SLOW_MIN_GAIN_PERCENT:
                        bus.warn(f"Upload gained only {gain:.1f}% in 5 minutes - cancelling and saving to USB")
                        tr.cancel("slow-stalled")
                        return
                    extended = True
                    bus.info(f"Upload gained {gain:.1f}% - giving it {fmt_duration(config.SLOW_EXTRA_SEC)} more")
                if extended and el >= config.SLOW_CHECK2_SEC + config.SLOW_EXTRA_SEC:
                    bus.warn("Upload is still not finished after the extra time - cancelling and saving to USB")
                    tr.cancel("slow-timeout")
                    return
            elif slow_since is not None:
                if recovered_since is None:
                    recovered_since = t
                elif t - recovered_since >= 60:
                    bus.info(f"Upload speed recovered ({human_speed(spd)})")
                    slow_since = recovered_since = p5 = p10 = None
                    extended = False


class ProgressLogger(threading.Thread):
    """Writes  [###-------] 30%  lines to the log while a file is being uploaded."""

    def __init__(self, transfer):
        super().__init__(daemon=True, name="upload-progress")
        self.transfer = transfer
        self._halt = threading.Event()

    def stop(self):
        self._halt.set()

    @staticmethod
    def bar(pct):
        n = max(0, min(10, int(pct // 10)))
        return "[" + "#" * n + "-" * (10 - n) + "]"

    def run(self):
        last = 0
        while not self._halt.wait(1.5):
            pct = int(self.transfer.percent() // 10) * 10
            if pct >= last + 10 and pct < 100:
                last = pct
                bus.raw("UPLOAD", f"{self.bar(pct)} {pct}%", tag="UPLOAD", level="info")


class Uploader(Worker):
    def __init__(self):
        super().__init__("uploader", interval=3)
        self.current = None
        self._flush = None                 # None | "pending" | "scan"
        self._attempts = {}
        self._hold_until = 0.0

    # -- external API ------------------------------------------------------
    def request_flush(self, scan=False):
        self._flush = "scan" if (scan or self._flush == "scan") else "pending"
        self.wake.set()

    def cancel_current(self, reason):
        cur = self.current
        if cur:
            cur["transfer"].cancel(reason)

    def status(self):
        cur = self.current
        if not cur:
            return None
        tr = cur["transfer"]
        speed = tr.speed(8)                        # recent speed (last ~8 s); falls back to the average
        return {"name": cur["item"].name, "percent": round(tr.percent(), 1), "sent": tr.sent, "total": tr.total,
                "speed": speed if speed is not None else tr.average_speed(), "average_speed": tr.average_speed(),
                "source": cur["source"]}

    # -- worker ------------------------------------------------------------
    def on_start(self):
        net = ctx.net
        if net:
            net.on_internet_restored.append(lambda: self.request_flush() if ctx.usb.flag_any() else None)

    def tick(self):
        if ctx.shutting_down.is_set() or now() < self._hold_until:
            return
        cfg = ctx.cfg.get()
        pipeline.ram_guard()
        items = pipeline.list_pending()
        if cfg["recording"]["save_mode"] == "usb":
            items = [i for i in items if not pipeline.needs_prepare(i, cfg)]     # big files are split first
            if items:
                self._save_to_usb_folder(items, cfg)
            return
        ready = [i for i in items if not pipeline.needs_prepare(i, cfg)]
        if ready:
            self._cloud_from_ram(ready, cfg)
            self.wake.set()
            return
        if self._flush:
            self._flush_usb(cfg)

    # -- 'Save to USB' mode ------------------------------------------------
    def _save_to_usb_folder(self, items, cfg):
        usb = ctx.usb
        dest = usb.recordings_dir(cfg)
        if not usb.present(dest):
            usb.note_missing_needed()
            self._hold_until = now() + 30
            return
        with usb.session():
            for it in items:
                if ctx.shutting_down.is_set():
                    return
                if claim(it.path):
                    try:
                        pipeline.save_item_to_usb(it)
                    finally:
                        release(it.path)

    # -- cloud: files waiting in RAM ---------------------------------------
    def _cloud_from_ram(self, ready, cfg):
        ok, reason = self.preflight(cfg)
        if not ok:
            if not ctx.usb.present():
                ctx.usb.note_missing_needed()
                self._hold_until = now() + 30
                return
            bus.warn(f"Cannot upload now ({reason}). Saving {len(ready)} file(s) to USB 'Pending for upload'")
            pipeline.save_all_pending_to_usb(reason=reason)
            return
        item = ready[0]
        if not claim(item.path):
            return
        try:
            self.upload_one(item, cfg, "ram")
        finally:
            release(item.path)

    # -- cloud: files waiting on the USB drive -----------------------------
    def _flush_usb(self, cfg):
        usb = ctx.usb
        if not usb.present():
            usb.note_missing_needed()
            self._flush = None
            return
        with usb.session():                               # wakes the drive, sleeps it again at the end
            pdir = usb.pending_dir()
            items = pipeline.list_items(pdir)
            usb.flag_set([i.name for i in items])
            if not items:
                bus.info("USB check finished: no files are waiting")
                self._flush = None
                return
            ok, reason = self.preflight(cfg)
            if not ok:
                bus.info(f"{len(items)} file(s) are waiting on USB; upload is not possible now ({reason})")
                self._flush = None
                return
            bus.info(f"Uploading {len(items)} file(s) from the USB drive")
            while not ctx.shutting_down.is_set():
                if pipeline.list_pending():
                    self.wake.set()                       # fresh recordings go first, flush continues later
                    return
                items = pipeline.list_items(pdir)
                if not items:
                    self._flush = None
                    usb.flag_set([])
                    bus.ok("All files from the USB drive were uploaded")
                    return
                it = items[0]
                if pipeline.needs_prepare(it, cfg):
                    try:
                        pipeline.prepare_item(it, out_dir=pdir, on_usb=True)
                        continue
                    except Exception as e:  # noqa: BLE001
                        bus.error(f"MP4 conversion failed for {it.name}: {mask(e)}")
                        self._flush = None
                        return
                if not self.upload_one(it, cfg, "usb"):
                    self._flush = None
                    return

    # -- checks ------------------------------------------------------------
    def preflight(self, cfg):
        """Internet first, then the cloud API. Returns (ok, reason)."""
        net = ctx.net
        if not netmon.check_internet():
            net.note_internet(False)
            return False, "no internet"
        net.note_internet(True)
        provider = cfg["recording"]["cloud_provider"]
        label = "Telegram" if provider == "telegram" else "Google Drive"
        if net.cloud_ok and now() - net.cloud_checked < 60:
            return True, ""
        try:
            if provider == "telegram" and config.telegram_large(cfg):
                from . import downloader
                ok, why = downloader.account_ready()
                if not ok:
                    raise telegram.TelegramError(why)
            elif provider == "telegram":
                tg = cfg["telegram"]
                if not tg["bot_token"] or not tg["chat_id"]:
                    raise telegram.TelegramError("Telegram bot token / chat ID are not set")
                telegram.get_me(tg["bot_token"])
            else:
                gdrive.check(cfg["gdrive"])
        except (telegram.TelegramError, gdrive.DriveError) as e:
            net.note_cloud(label, False, mask(e))
            return False, f"{label} API is not working: {mask(e)}"
        net.note_cloud(label, True)
        return True, ""

    # -- one upload --------------------------------------------------------
    def upload_one(self, item, cfg, source):
        """Upload one file. Returns True on success."""
        provider = cfg["recording"]["cloud_provider"]
        label = "Telegram" if provider == "telegram" else "Google Drive"
        fid = item.fid
        transfer = Transfer(item.name, item.size)
        self.current = {"item": item, "transfer": transfer, "source": source}
        monitor = SlowMonitor(transfer, item)
        monitor.start()
        progress = ProgressLogger(transfer)
        progress.start()
        track(fid, f"Upload to {label} started", status="uploading")
        bus.info(f"Uploading {item.name} ({human_size(item.size)}) to {label}")
        result, err = "ok", ""
        try:
            if provider == "telegram":
                self._upload_telegram(item, cfg, transfer)
            else:
                self._upload_drive(item, cfg, transfer)
        except Cancelled:
            result = "cancel"
        except Exception as e:  # noqa: BLE001
            if transfer.cancelled:
                result = "cancel"
            else:
                result, err = "error", mask(e)
                if isinstance(e, telegram.TelegramError) and e.retry_after:
                    self._hold_until = now() + min(60, e.retry_after)
        finally:
            monitor.stop()
            progress.stop()
            self.current = None

        took = now() - transfer.started
        if result == "ok":
            pipeline.remove_item(item)
            if source == "usb":
                ctx.usb.flag_remove(item.name)
            self._attempts.pop(item.path, None)
            track(fid, f"Uploaded to {label} in {fmt_duration(took)} ({human_speed(transfer.average_speed())})",
                  status="uploaded")
            track(fid, "Deleted from " + ("USB" if source == "usb" else "RAM"))
            bus.ok(f"Uploaded {item.name} to {label} in {fmt_duration(took)}")
            return True

        reason = transfer.cancel_reason or ""
        if result == "cancel":
            if reason == "shutdown":
                track(fid, "Upload cancelled (shutdown)")
                return False
            msg = {"slow-stalled": "Upload cancelled: too slow and no real progress",
                   "slow-timeout": "Upload cancelled: still too slow after the extra time"}.get(reason, "Upload cancelled")
            track(fid, msg)
            if source == "ram":
                pipeline.save_item_to_usb(item, reason="slow upload")
            else:
                track(fid, "Kept on the USB drive", status="usb_pending")
            return False

        # error
        n = self._attempts[item.path] = self._attempts.get(item.path, 0) + 1
        track(fid, f"Upload failed (attempt {n}/{MAX_ATTEMPTS}): {err}", status="pending" if source == "ram" else
              "usb_pending")
        bus.error(f"Upload of {item.name} failed: {err}")
        if n >= MAX_ATTEMPTS and source == "ram":
            self._attempts.pop(item.path, None)
            pipeline.save_item_to_usb(item, reason="upload kept failing")
        else:
            self._hold_until = max(self._hold_until, now() + 10)
        return False

    def _upload_telegram(self, item, cfg, transfer):
        tg = cfg["telegram"]
        large_ok = config.telegram_large(cfg)         # bigger than 50 MB -> user account (up to 2 GB)
        if item.size > TELEGRAM_MAX and not large_ok:
            raise telegram.TelegramError("File is bigger than Telegram's 50 MB limit (lower the split size)",
                                         fatal=True)
        send_path, tmpdir = item.path, None
        if item.name.endswith(".mkv"):               # RAM keeps MKV; Telegram gets a streamable MP4 made just now
            tmpdir = os.path.join(config.TMP_DIR, "tg_" + uuid.uuid4().hex[:8])
            parts = media.make_mp4_parts(item.path, tmpdir, os.path.splitext(item.name)[0], 1 << 40)
            send_path = parts[0]
            if os.path.getsize(send_path) > TELEGRAM_MAX and not large_ok:
                shutil.rmtree(tmpdir, ignore_errors=True)
                raise telegram.TelegramError("File is bigger than Telegram's 50 MB limit (lower the split size)",
                                             fatal=True)
        info = media.probe_file(send_path)
        thumb = os.path.join(config.TMP_DIR, f"thumb_{uuid.uuid4().hex[:8]}.jpg")
        os.makedirs(config.TMP_DIR, exist_ok=True)
        try:
            media.make_thumbnail(send_path, thumb)
            transfer.check()
            if large_ok:
                # "My account" mode: every file goes with the signed-in Telegram account (up to 2 GB)
                from . import downloader
                transfer.total = os.path.getsize(send_path)
                try:
                    downloader.send_large_file(send_path, build_caption(item.meta), thumb, info["duration"],
                                               info["width"], info["height"], transfer)
                except downloader.DownloaderError as e:
                    raise telegram.TelegramError(f"Large file ({human_size(os.path.getsize(send_path))}): {e}",
                                                 fatal=True)
            else:
                telegram.send_video(tg["bot_token"], tg["chat_id"], send_path, build_caption(item.meta), transfer,
                                    thumb=thumb, duration=info["duration"], width=info["width"],
                                    height=info["height"])
        finally:
            try:
                os.remove(thumb)
            except OSError:
                pass
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    def _upload_drive(self, item, cfg, transfer):
        gd = cfg["gdrive"]
        folder = self._drive_folder(gd, item.meta)
        mime = "video/mp4" if item.name.endswith(".mp4") else "video/x-matroska"
        try:
            gdrive.upload_file(gd, item.path, item.name, folder, transfer, mime)
        except gdrive.DriveError as e:
            if "not found" in str(e).lower():                 # folder was deleted in Drive -> forget cached ids
                ctx.cfg.update(lambda c: c["gdrive"]["folder_ids"].clear())
            raise

    @staticmethod
    def _drive_folder(gd, meta):
        ids = gd.get("folder_ids", {})
        root = ids.get("root")
        changed = False
        if not root:
            root = gdrive.ensure_folder(gd, gd.get("folder_name") or "CCTV-SYSTEM")
            ids["root"], changed = root, True
        folder = root
        if gd.get("per_camera_folders", True):
            key = f"cam:{meta.get('camera_id', meta.get('camera', 'cam'))}"
            if key not in ids:
                ids[key] = gdrive.ensure_folder(gd, meta.get("camera", "Camera"), parent=root)
                changed = True
            folder = ids[key]
        if changed:
            ctx.cfg.update(lambda c: c["gdrive"]["folder_ids"].update(ids))
        return folder
