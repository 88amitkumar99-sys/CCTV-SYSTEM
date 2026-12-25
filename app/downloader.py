"""Download Recording: find the recordings that CCTV-SYSTEM uploaded to Telegram and download them to the USB drive.

A bot cannot read old messages, so this page signs in with a Telegram *user* account (API ID, API hash, phone number and
the login code Telegram sends) using Telethon. The login session is kept in the data volume (small file on the SD card).

Names that are understood (the date and the time of the recording are read from the file name, or from the caption when
Telegram did not keep the file name):

    cam_1_2026-11-22_02-18-45-AM_to_02-21-00-AM.mp4          new naming of CCTV-SYSTEM
    cam_1_2026-11-22_11-45-00-PM_to_12-00-00-AM_part2of3.mp4  ... with parts
    CAMBOT-1_18-07-2026_09-45-30-PM_to_10-15-00-PM.mp4        recordings of the old "cambot" container
    CAM1 2:00 AM to 2:15 AM / 05:08:26 Part 1/3               caption of CCTV-SYSTEM

Everything that talks to Telegram runs on one asyncio loop in a background thread. The page itself is protected by the
panel password (see web.py), so there is no login code in here.
"""
import asyncio
import concurrent.futures
import logging
import os
import re
import shutil
import socket
import threading
import time
from datetime import date, datetime, timedelta

from flask import Response, jsonify, request

from . import config, ctx
from .logbus import bus
from .providers import telegram as tgbot
from .util import atomic_write_json, mask, read_json

log = logging.getLogger("downloader")

SETTINGS_PATH = os.path.join(config.DATA_DIR, "downloader.json")
SESSION_PATH = os.path.join(config.DATA_DIR, "downloader_session")      # Telethon adds ".session"
MAX_SCAN_RESULTS = 3000
RETRY_WAITS = (4, 12)               # seconds before retry round 1 and 2 (failed files are tried twice more)
LOW_SPACE_MARGIN = 64 * 1024 * 1024


class DownloaderError(Exception):
    """A problem that can be shown to the user as it is."""


class _Cancelled(Exception):
    pass


# =============================================================================== names / filters (pure functions)
_NEW_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})_(\d{1,2})-(\d{2})(?:-(\d{2}))?-(AM|PM)", re.I)
_OLD_RE = re.compile(r"(\d{2})-(\d{2})-(\d{4})_(\d{1,2})-(\d{2})(?:-(\d{2}))?-(AM|PM)", re.I)
_CAP_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)", re.I)
_CAP_DATE = re.compile(r"(?m)^\s*(\d{2}):(\d{2}):(\d{2})(?!\d)")
_CAP_OLD = re.compile(r"(\d{2})-(\d{2})-(\d{4}).*?(\d{1,2}):(\d{2})\s*(AM|PM)", re.I | re.S)
_PART_RES = (re.compile(r"_part\s*(\d+)\s*(?:of|_)\s*(\d+)", re.I),
             re.compile(r"\bPart\s+(\d+)\s*/\s*(\d+)", re.I))


def _date(y, m, d):
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def _clock_ok(h, m):
    return 1 <= int(h) <= 12 and 0 <= int(m) <= 59


def _find_start(text):
    """-> (date, hour12, minute, 'AM'|'PM') or None."""
    if not text:
        return None
    m = _NEW_RE.search(text)
    if m and _clock_ok(m[4], m[5]):
        d = _date(m[1], m[2], m[3])
        if d:
            return d, int(m[4]), int(m[5]), m[7].upper()
    m = _OLD_RE.search(text)
    if m and _clock_ok(m[4], m[5]):
        d = _date(m[3], m[2], m[1])
        if d:
            return d, int(m[4]), int(m[5]), m[7].upper()
    # caption of CCTV-SYSTEM:  "CAM1 2:00 AM to 2:15 AM\n05:08:26 Part 1/3"   (date = DD:MM:YY)
    t, dd = _CAP_TIME.search(text), _CAP_DATE.search(text)
    if t and dd and _clock_ok(t[1], t[2]):
        d = _date(2000 + int(dd[3]), dd[2], dd[1])
        if d:
            return d, int(t[1]), int(t[2]), t[3].upper()
    m = _CAP_OLD.search(text)                       # caption of the old cambot
    if m and _clock_ok(m[4], m[5]):
        d = _date(m[3], m[2], m[1])
        if d:
            return d, int(m[4]), int(m[5]), m[6].upper()
    return None


_END_NAME = re.compile(r"_to_(?:\d{4}-\d{2}-\d{2}_)?(\d{1,2})-(\d{2})(?:-(\d{2}))?-(AM|PM)", re.I)
_END_CAP = re.compile(r"\d{1,2}:\d{2}\s*(?:AM|PM)\s*to\s*(\d{1,2}):(\d{2})\s*(AM|PM)", re.I)


def _find_end(*texts):
    """'08:53 PM' - when the recording ended (from  ..._to_08-53-PM  or the caption  '8:47 PM to 8:53 PM')."""
    for t in texts:
        if not t:
            continue
        m = _END_NAME.search(t)
        if m and _clock_ok(m[1], m[2]):
            return f"{int(m[1]):02d}:{m[2]} {m[4].upper()}"
        m = _END_CAP.search(t)
        if m and _clock_ok(m[1], m[2]):
            return f"{int(m[1]):02d}:{m[2]} {m[3].upper()}"
    return ""


def parse_recording(name, caption=""):
    """Recording facts from a file name / caption: {"date", "hour", "minute", "ampm", "part", "parts"} or None."""
    found = _find_start(name) or _find_start(caption)
    if not found:
        return None
    d, hour, minute, ampm = found
    part = parts = 0
    for text in (name, caption):
        for rx in _PART_RES:
            m = rx.search(text or "")
            if m:
                part, parts = int(m[1]), int(m[2])
                break
        if part:
            break
    return {"date": d, "hour": hour, "minute": minute, "ampm": ampm, "part": part, "parts": parts,
            "end": _find_end(name, caption)}


def hour_keys(am_hours, pm_hours):
    keys = set()
    for hours, ap in ((am_hours or [], "AM"), (pm_hours or [], "PM")):
        for h in hours:
            h = int(h)
            if not 1 <= h <= 12:
                raise ValueError("Hours must be between 1 and 12")
            keys.add(f"{h:02d}-{ap}")
    return keys


def matches(info, start_date, end_date, keys):
    if start_date and info["date"] < start_date:
        return False
    if end_date and info["date"] > end_date:
        return False
    return not keys or f"{info['hour']:02d}-{info['ampm']}" in keys


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024.0


def fmt_speed(bps):
    return f"{bps / 1048576:.2f} MB/s" if bps > 1048576 else f"{bps / 1024:.1f} KB/s"


def group_files(entries):
    """entries: [{"id", "name", "bytes", "info"}]  ->  list of date groups, newest date first."""
    by_date = {}
    for e in entries:
        info = e["info"]
        label = f"{info['hour']:02d}:{info['minute']:02d} {info['ampm']}"
        if info["part"]:
            label += f" · Part {info['part']}/{info['parts']}"
        start = f"{info['hour']:02d}:{info['minute']:02d} {info['ampm']}"
        rng = f"{start} to {info['end']}" if info.get("end") else start
        if info["part"]:
            rng += f" · Part {info['part']}/{info['parts']}"
        item = {"id": e["id"], "name": e["name"], "label": label, "range": rng, "day": info["date"].isoformat(),
                "bytes": e["bytes"], "size_str": fmt_bytes(e["bytes"]),
                "sort": (0 if info["hour"] == 12 else info["hour"], info["minute"], info["part"])}
        g = by_date.setdefault(info["date"], {"am": [], "pm": []})
        g["am" if info["ampm"] == "AM" else "pm"].append(item)
    out = []
    for d in sorted(by_date, reverse=True):
        g = by_date[d]
        for ap in ("am", "pm"):
            g[ap].sort(key=lambda x: x["sort"])
            for it in g[ap]:
                del it["sort"]
        out.append({"date": d.strftime("%d-%m-%Y"), "iso": d.isoformat(), "am": g["am"], "pm": g["pm"],
                    "am_size": fmt_bytes(sum(i["bytes"] for i in g["am"])),
                    "pm_size": fmt_bytes(sum(i["bytes"] for i in g["pm"]))})
    return out


def clean_dest(path):
    """The download folder must be on the USB drive (never on the SD card)."""
    p = (path or "").strip() or default_download_path()
    n = os.path.normpath(p)
    if not n.startswith("/") or ".." in p.split("/"):
        raise DownloaderError("Enter the full path of a folder on the USB drive, for example "
                              f"{default_download_path()}")
    root = config.USB_ROOT.rstrip("/")
    if not (n == root or n.startswith(root + "/")):
        raise DownloaderError(f"The folder must be on the USB drive, so it has to start with {root}")
    return n


def safe_filename(name, fallback):
    n = os.path.basename(str(name or "")).strip().replace("\x00", "")
    n = re.sub(r'[\\/:*?"<>|\r\n]+', "_", n).strip(". ")
    return n[:200] or fallback


def default_download_path():
    return os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME, "Telegram-Downloads")


OLD_DEFAULT_PATH = os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME, "Telegram downloads")


# =============================================================================== settings
_settings_lock = threading.Lock()


def load_settings():
    d = read_json(SETTINGS_PATH, {}) or {}
    out = {k: str(d.get(k) or "") for k in ("api_id", "api_hash", "phone", "chat_target")}
    p = str(d.get("download_path") or "")
    out["download_path"] = default_download_path() if not p or p.rstrip("/") == OLD_DEFAULT_PATH else p
    return out


def save_settings(s):
    with _settings_lock:
        atomic_write_json(SETTINGS_PATH, s)


def public_settings(s):
    h = s["api_hash"]
    return {"api_id": s["api_id"], "phone": s["phone"], "chat_target": s["chat_target"],
            "download_path": s["download_path"], "has_api_hash": bool(h),
            "api_hash_hint": ("*" * 6 + h[-4:]) if len(h) > 6 else ("*" * 6 if h else "")}


# =============================================================================== Telethon
_tele = {"checked": False, "mod": None, "errors": None, "error": ""}


def telethon_mod():
    """(telethon, telethon.errors) or raises DownloaderError when the package is missing."""
    if not _tele["checked"]:
        try:
            import telethon
            from telethon import errors
            _tele.update(mod=telethon, errors=errors, error="")
        except ImportError:
            _tele["error"] = ("The Telegram library (telethon) is not installed in this container. Rebuild the image: "
                              "requirements.txt already lists it.")
        _tele["checked"] = True
    if _tele["mod"] is None:
        raise DownloaderError(_tele["error"])
    return _tele["mod"], _tele["errors"]


def telethon_error():
    try:
        telethon_mod()
        return ""
    except DownloaderError as e:
        return str(e)


def _err_text(exc):
    """A readable message for the usual Telegram errors."""
    try:
        _, errors = telethon_mod()
    except DownloaderError:
        return mask(exc)
    name = type(exc).__name__
    if name == "FloodWaitError":
        return f"Telegram asks you to wait {getattr(exc, 'seconds', '?')} seconds before trying again."
    if name in ("PhoneCodeInvalidError", "PhoneCodeEmptyError"):
        return "Wrong login code."
    if name == "PhoneCodeExpiredError":
        return "The login code has expired. Send a new code."
    if name in ("PasswordHashInvalidError",):
        return "Wrong two-step verification password."
    if name in ("PhoneNumberInvalidError", "PhoneNumberBannedError"):
        return "Telegram does not accept this phone number (use the international format, e.g. +919876543210)."
    if name in ("ApiIdInvalidError", "ApiIdPublishedFloodError"):
        return "The API ID / API hash is not valid. Copy both again from my.telegram.org."
    return mask(exc) or name


class _Engine:
    """One Telethon client, living on its own asyncio loop in a background thread."""

    def __init__(self):
        self._lock = threading.RLock()
        self.loop = None
        self.client = None
        self.creds = None
        self.phone = ""
        self.code_hash = None
        self.cache = {}                     # message id (str) -> telethon message (filled by a scan)
        self.names = {}                     # message id (str) -> file name used on the drive

    # -- loop ---------------------------------------------------------------
    def _get_loop(self):
        with self._lock:
            if self.loop is None:
                loop = asyncio.new_event_loop()

                def run(l):
                    asyncio.set_event_loop(l)
                    l.run_forever()
                threading.Thread(target=run, args=(loop,), daemon=True, name="telethon-loop").start()
                self.loop = loop
            return self.loop

    def run(self, coro, timeout=None):
        fut = asyncio.run_coroutine_threadsafe(coro, self._get_loop())
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise

    # -- client ---------------------------------------------------------------
    def client_for(self, s):
        tele, _ = telethon_mod()
        api_id, api_hash = s["api_id"].strip(), s["api_hash"].strip()
        if not api_id.isdigit() or not api_hash:
            raise DownloaderError("Enter the API ID and the API hash in Telegram settings first.")
        key = (api_id, api_hash)
        with self._lock:
            if self.client is not None and self.creds == key:
                return self.client
            old = self.client
            self.client = self.creds = None
        if old is not None:
            self._disconnect(old)
            self._remove_session()          # a session belongs to one API ID
        os.makedirs(config.DATA_DIR, exist_ok=True)

        async def make():
            return tele.TelegramClient(SESSION_PATH, int(api_id), api_hash)
        client = self.run(make(), timeout=20)
        with self._lock:
            self.client, self.creds = client, key
        return client

    def _disconnect(self, client):
        async def go():
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.run(go(), timeout=10)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _remove_session():
        for suffix in (".session", ".session-journal"):
            try:
                os.remove(SESSION_PATH + suffix)
            except OSError:
                pass

    def reset(self, remove_session=True):
        with self._lock:
            old, self.client, self.creds = self.client, None, None
            self.cache.clear()
            self.names.clear()
            self.code_hash = None
        if old is not None:
            self._disconnect(old)
        if remove_session:
            self._remove_session()


engine = _Engine()


async def _co_status(client):
    if not client.is_connected():
        await asyncio.wait_for(client.connect(), timeout=5)
    ok = client.is_connected()
    return ok, (await client.is_user_authorized()) if ok else False


async def _co_send_code(client, phone):
    if not client.is_connected():
        await client.connect()
    if await client.is_user_authorized():
        return "already", None
    sent = await client.send_code_request(phone)
    return "sent", sent.phone_code_hash


async def _co_sign_in(client, phone, code, code_hash, password):
    _, errors = telethon_mod()
    if not client.is_connected():
        await client.connect()
    if password:
        await client.sign_in(password=password)
        return "done"
    try:
        await client.sign_in(phone, code, phone_code_hash=code_hash)
    except errors.SessionPasswordNeededError:
        return "need_password"
    return "done"


async def _co_logout(client):
    try:
        if not client.is_connected():
            await client.connect()
        await client.log_out()
    except Exception:  # noqa: BLE001
        pass


async def _co_send_file(client, target, path, caption, thumb, duration, width, height, transfer):
    """Upload one big video (up to 2 GB) with the user account. `transfer` shows progress and can cancel."""
    if not client.is_connected():
        await client.connect()
    if not await client.is_user_authorized():
        raise DownloaderError("The Telegram account is not signed in. Sign in on the Download Recording page first.")
    entity = await client.get_input_entity(target)
    last = [0]

    def on_progress(sent, total):
        transfer.total = total or transfer.total
        transfer.add(max(0, sent - last[0]))
        last[0] = sent
        transfer.check()                      # raises Cancelled inside Telethon's loop -> upload stops
    kw = {}
    try:
        tele, _ = telethon_mod()
        from telethon.tl.types import DocumentAttributeVideo
        if duration and width and height:
            kw["attributes"] = [DocumentAttributeVideo(duration=int(duration), w=int(width), h=int(height),
                                                       supports_streaming=True)]
    except Exception:  # noqa: BLE001
        pass
    await client.send_file(entity, path, caption=caption, thumb=thumb if thumb and os.path.exists(thumb) else None,
                           supports_streaming=True, progress_callback=on_progress, **kw)


def account_ready():
    """(ok, text): is the Telegram user account signed in? Used before uploading in "my account" mode."""
    if telethon_error():
        return False, telethon_error()
    s = load_settings()
    if not (s["api_id"] and s["api_hash"]):
        return False, "Telegram account: enter API ID / API hash and sign in (Recording Config)"
    try:
        _connected, logged = engine.run(_co_status(engine.client_for(s)), timeout=8)
    except Exception as e:  # noqa: BLE001
        return False, f"Telegram account is not reachable: {mask(e)}"
    return (True, "") if logged else (False, "Telegram account is not signed in (Recording Config)")


def send_large_file(path, caption, thumb, duration, width, height, transfer):
    """Used by the uploader for recordings above the bot limit (50 MB). Raises DownloaderError with a readable text."""
    s = load_settings()
    if telethon_error():
        raise DownloaderError(telethon_error())
    client = engine.client_for(s)
    target = _chat_target(s["chat_target"]) if s["chat_target"].strip() else None
    if target is None:
        tg = ctx.cfg.get()["telegram"]
        cid = (tg.get("chat_id") or "").strip()
        if cid and not cid.startswith("-") and cid.isdigit() and tg.get("bot_token"):
            # private chat with the bot: the account has to write to the bot itself (not to "Saved Messages")
            try:
                if time.time() - _bot_cache["at"] > 600 or not _bot_cache["username"]:
                    me = tgbot.get_me(tg["bot_token"])
                    _bot_cache.update(at=time.time(), username=me.get("username", ""))
                if _bot_cache["username"]:
                    target = "@" + _bot_cache["username"]
            except Exception:  # noqa: BLE001
                target = None
        if target is None:
            target = int(cid) if cid.lstrip("-").isdigit() else (cid or "me")
    if not target:
        target = "me"                           # Saved Messages
    engine.run(_co_send_file(client, target, path, caption, thumb, duration, width, height, transfer))


def _chat_target(t):
    t = (t or "").strip()
    return int(t) if re.fullmatch(r"-?\d+", t) else t


def _fallback_name(mid, info):
    """File name for a message whose file name was not kept by Telegram (the recording time stays visible)."""
    n = f"CCTV_{info['date']:%Y-%m-%d}_{info['hour']:02d}-{info['minute']:02d}-00-{info['ampm']}"
    if info["part"]:
        n += f"_part{info['part']}of{info['parts']}"
    return f"{n}_{mid}.mp4"


async def _co_scan(client, cache, names, target, start_date, end_date, keys):
    if not client.is_connected():
        await client.connect()
    if not await client.is_user_authorized():
        raise DownloaderError("Not signed in to Telegram. Log in first.")
    try:
        entity = await client.get_input_entity(_chat_target(target))
    except Exception as e:  # noqa: BLE001
        raise DownloaderError("Could not find that chat. Use the @username of your CCTV bot "
                              f"(open the bot once in Telegram and press Start). {_err_text(e)}")
    cache.clear()
    names.clear()
    entries, truncated = [], False
    # messages come newest first; a recording is never uploaded before it was recorded, so we can stop early
    cutoff = (start_date - timedelta(days=2)) if start_date else None
    async for message in client.iter_messages(entity):
        if cutoff is not None and message.date is not None and message.date.date() < cutoff:
            break
        if not getattr(message, "document", None) or not message.file:
            continue
        info = parse_recording(message.file.name or "", message.message or "")
        if not info or not matches(info, start_date, end_date, keys):
            continue
        if len(entries) >= MAX_SCAN_RESULTS:
            truncated = True
            break
        mid = str(message.id)
        fname = safe_filename(message.file.name, _fallback_name(mid, info))
        cache[mid] = message
        names[mid] = fname
        entries.append({"id": mid, "name": fname, "bytes": int(message.file.size or 0), "info": info})
    return entries, truncated


async def _co_thumb(client, msg):
    if not client.is_connected():
        await client.connect()
    return await client.download_media(msg, thumb=-1, file=bytes)


# =============================================================================== download job
class _Progress:
    def __init__(self):
        self._lock = threading.Lock()
        self.cancel = threading.Event()
        self.reset()

    def reset(self):
        with self._lock:
            self._d = {"status": "idle", "current_file": "", "file_percent": 0, "download_speed": "0 KB/s",
                       "total_files": 0, "downloaded_files": 0, "skipped_files": 0, "failed_files_count": 0,
                       "failed_list_names": [], "bytes_total": 0, "bytes_done": 0, "message": "", "saved_to": ""}
        self.cancel.clear()

    def set(self, **kw):
        with self._lock:
            self._d.update(kw)

    def add(self, key, n=1):
        with self._lock:
            self._d[key] += n

    def get(self):
        with self._lock:
            d = dict(self._d)
            d["failed_list_names"] = list(d["failed_list_names"])
        bt = d["bytes_total"]
        d["overall_percent"] = min(100, int(d["bytes_done"] * 100 / bt)) if bt else 0
        return d


prog = _Progress()


async def _sleep_cancellable(seconds):
    end = time.time() + seconds
    while time.time() < end and not prog.cancel.is_set():
        await asyncio.sleep(0.4)


async def _co_download(ids, dest):
    client = engine.client
    if client is None:
        raise DownloaderError("Not signed in to Telegram.")
    if not client.is_connected():
        await client.connect()
    os.makedirs(dest, exist_ok=True)

    msgs = {i: engine.cache.get(i) for i in ids}
    sizes = {i: int(getattr(m.file, "size", 0) or 0) if m is not None else 0 for i, m in msgs.items()}
    names = {i: engine.names.get(i) or f"CCTV_{i}.mp4" for i in ids}
    prog.set(status="downloading", total_files=len(ids), bytes_total=sum(sizes.values()), bytes_done=0,
             saved_to=dest, message="")
    need = sum(sizes[i] for i in ids if not (os.path.exists(os.path.join(dest, names[i]))
                                             and os.path.getsize(os.path.join(dest, names[i])) == sizes[i]))
    free = shutil.disk_usage(dest).free
    if need + LOW_SPACE_MARGIN > free:
        raise DownloaderError(f"Not enough free space on the drive: {fmt_bytes(need)} needed, {fmt_bytes(free)} free.")

    smooth = [0.0]
    done_bytes = [0]

    async def one(i):
        msg = msgs.get(i)
        if msg is None:
            return "failed"
        final = os.path.join(dest, names[i])
        part = final + ".part"
        prog.set(current_file=names[i], file_percent=0)
        if os.path.exists(final) and sizes[i] and os.path.getsize(final) == sizes[i]:
            prog.add("skipped_files")
            done_bytes[0] += sizes[i]
            prog.set(bytes_done=done_bytes[0], file_percent=100)
            return "skipped"
        last = [time.time(), 0]

        def on_progress(received, total):
            if prog.cancel.is_set():
                raise _Cancelled()
            t = time.time()
            if t - last[0] >= 0.4 or received == total:
                dt = t - last[0]
                if dt > 0:
                    inst = (received - last[1]) / dt
                    smooth[0] = inst if smooth[0] == 0.0 else 0.35 * inst + 0.65 * smooth[0]
                prog.set(file_percent=int(received * 100 / total) if total else 0, download_speed=fmt_speed(smooth[0]),
                         bytes_done=done_bytes[0] + received)
                last[0], last[1] = t, received

        try:
            await client.download_media(msg, file=part, progress_callback=on_progress)
            if sizes[i] and os.path.getsize(part) != sizes[i]:
                raise OSError("the downloaded file has the wrong size")
            os.replace(part, final)
            done_bytes[0] += sizes[i]
            prog.set(bytes_done=done_bytes[0])
            return "success"
        except _Cancelled:
            return "cancelled"
        except Exception as e:  # noqa: BLE001
            log.warning("download of %s failed: %s", names[i], mask(e))
            if type(e).__name__ == "FloodWaitError":
                await _sleep_cancellable(min(int(getattr(e, "seconds", 5)), 60))
            return "failed"
        finally:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass

    failed = []
    queue = list(ids)
    for attempt in range(len(RETRY_WAITS) + 1):
        if attempt:
            prog.set(current_file=f"Waiting before retry {attempt} of {len(RETRY_WAITS)} for {len(queue)} file(s)...",
                     download_speed="waiting")
            await _sleep_cancellable(RETRY_WAITS[attempt - 1])
        failed = []
        for i in queue:
            if prog.cancel.is_set():
                break
            res = await one(i)
            if res == "success":
                prog.add("downloaded_files")
                bus.info(f"Downloaded {names[i]}", tag="DOWNLOAD")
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
    prog.set(status="done", file_percent=100, download_speed="0 KB/s", current_file="",
             failed_files_count=len(failed), failed_list_names=[names[i] for i in failed])
    ok = d["downloaded_files"] + d["skipped_files"]
    msg = f"{ok} of {len(ids)} file(s) are on the drive in {dest}"
    (bus.ok if not failed else bus.error)(msg + (f"; {len(failed)} failed" if failed else ""), tag="DOWNLOAD")
    prog.set(message=msg)


def _download_worker(ids, dest):
    try:
        with ctx.usb.session():                # the drive is put to sleep again when the download is over
            engine.run(_co_download(ids, dest))
    except Exception as e:  # noqa: BLE001
        log.warning("download stopped: %s", mask(e))
        why = "The USB drive was removed or stopped answering. Connect it again and start the download again." if not ctx.usb.present() else _err_text(e)
        prog.set(status="error", message=f"Download stopped: {why}", download_speed="0 KB/s")
        bus.error(f"Download stopped: {why}", tag="DOWNLOAD")


# =============================================================================== HTTP routes
def _internet():
    for host in ("1.1.1.1", "8.8.8.8"):
        try:
            socket.create_connection((host, 53), timeout=2.5).close()
            return True
        except OSError:
            continue
    return False


def _err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


def _parse_day(text):
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise DownloaderError("Please use valid dates.")


_bot_cache = {"at": 0.0, "username": ""}


def register(app):
    def body():
        return request.get_json(force=True, silent=True) or {}

    @app.errorhandler(DownloaderError)
    def _de(e):
        return _err(str(e))

    @app.get("/api/dl/settings")
    def dl_settings():
        return jsonify({"ok": True, "settings": public_settings(load_settings()), "telethon_error": telethon_error(),
                        "default_path": default_download_path(), "usb_root": config.USB_ROOT})

    @app.put("/api/dl/settings")
    def dl_settings_save():
        d, s = body(), load_settings()
        old = (s["api_id"], s["api_hash"])
        api_id = str(d.get("api_id", s["api_id"])).strip()
        if api_id and not api_id.isdigit():
            return _err("The API ID is a number (for example 1234567).")
        s["api_id"] = api_id
        if (d.get("api_hash") or "").strip():
            s["api_hash"] = d["api_hash"].strip()
        s["phone"] = str(d.get("phone", s["phone"])).strip()
        s["chat_target"] = str(d.get("chat_target", s["chat_target"])).strip()
        if "download_path" in d:
            s["download_path"] = clean_dest(d["download_path"])
        save_settings(s)
        if (s["api_id"], s["api_hash"]) != old:
            engine.reset()                 # other API ID: the old login does not belong to it
        return jsonify({"ok": True, "settings": public_settings(s)})

    @app.get("/api/dl/status")
    def dl_status():
        s = load_settings()
        out = {"ok": True, "internet": _internet(), "connected": False, "logged_in": False,
               "telethon_error": telethon_error(), "download": prog.get(), "usb_present": bool(ctx.usb.present())}
        if out["telethon_error"] or not (s["api_id"].isdigit() and s["api_hash"]):
            return jsonify(out)
        try:
            client = engine.client_for(s)
            out["connected"], out["logged_in"] = engine.run(_co_status(client), timeout=8)
        except Exception:  # noqa: BLE001
            pass
        return jsonify(out)

    @app.get("/api/dl/bot")
    def dl_bot():
        """@username of the CCTV bot (from the bot token saved under Telegram settings of the recording)."""
        token = ctx.cfg.get()["telegram"]["bot_token"]
        if not token:
            return _err("No bot token is saved yet. Set up Telegram under Camera Setup first.")
        if time.time() - _bot_cache["at"] > 600 or not _bot_cache["username"]:
            try:
                me = tgbot.get_me(token)
            except tgbot.TelegramError as e:
                return _err(f"Could not ask Telegram for the bot: {e}")
            _bot_cache.update(at=time.time(), username=me.get("username", ""))
        return jsonify({"ok": True, "username": "@" + _bot_cache["username"] if _bot_cache["username"] else ""})

    # -- login -----------------------------------------------------------------
    @app.post("/api/dl/login/send")
    def dl_login_send():
        d, s = body(), load_settings()
        for k in ("api_id", "api_hash", "phone"):
            if (d.get(k) or "").strip():
                s[k] = d[k].strip()
        if not s["phone"]:
            return _err("Enter your phone number (with the country code).")
        save_settings(s)
        client = engine.client_for(s)
        try:
            state, code_hash = engine.run(_co_send_code(client, s["phone"]), timeout=30)
        except Exception as e:  # noqa: BLE001
            return _err(_err_text(e))
        engine.phone, engine.code_hash = s["phone"], code_hash
        return jsonify({"ok": True, "state": state})

    @app.post("/api/dl/login/verify")
    def dl_login_verify():
        d, s = body(), load_settings()
        code, password = (d.get("otp") or "").strip(), d.get("password") or ""
        if not code and not password:
            return _err("Enter the login code from Telegram.")
        if not engine.client:
            return _err("Press Send login code first.")
        try:
            state = engine.run(_co_sign_in(engine.client, engine.phone or s["phone"], code, engine.code_hash, password),
                               timeout=30)
        except Exception as e:  # noqa: BLE001
            return _err(_err_text(e))
        return jsonify({"ok": True, "state": state})

    @app.post("/api/dl/logout")
    def dl_logout():
        client = engine.client
        if client is not None:
            try:
                engine.run(_co_logout(client), timeout=15)
            except Exception:  # noqa: BLE001
                pass
        engine.reset()
        return jsonify({"ok": True})

    # -- scan / thumbnails -------------------------------------------------------
    @app.post("/api/dl/scan")
    def dl_scan():
        d, s = body(), load_settings()
        if prog.get()["status"] == "downloading":
            return _err("A download is running. Wait for it to finish or cancel it.", 409)
        if (d.get("chat_target") or "").strip():
            s["chat_target"] = d["chat_target"].strip()
        if "download_path" in d:
            s["download_path"] = clean_dest(d["download_path"])
        if not s["chat_target"]:
            return _err("Enter the bot username (or chat) in Telegram settings.")
        start, end = _parse_day(d.get("start_date")), _parse_day(d.get("end_date"))
        if start and end and start > end:
            return _err("The start date is after the end date.")
        try:
            keys = hour_keys(d.get("am_hours"), d.get("pm_hours"))
        except (ValueError, TypeError) as e:
            return _err(str(e))
        save_settings(s)
        client = engine.client_for(s)
        try:
            entries, truncated = engine.run(_co_scan(client, engine.cache, engine.names, s["chat_target"], start, end,
                                                     keys), timeout=600)
        except DownloaderError:
            raise
        except Exception as e:  # noqa: BLE001
            return _err(_err_text(e))
        groups = group_files(entries)
        bus.info(f"Download Recording: found {len(entries)} file(s) in {len(groups)} day(s)", tag="DOWNLOAD")
        return jsonify({"ok": True, "groups": groups, "total": len(entries), "truncated": truncated,
                        "max_results": MAX_SCAN_RESULTS})

    @app.get("/api/dl/thumb/<mid>")
    def dl_thumb(mid):
        msg, client = engine.cache.get(str(mid)), engine.client
        if msg is None or client is None:
            return Response(status=404)
        try:
            data = engine.run(_co_thumb(client, msg), timeout=25)
        except Exception:  # noqa: BLE001
            data = None
        if not data:
            return Response(status=404)
        return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})

    # -- download ------------------------------------------------------------------
    @app.post("/api/dl/download")
    def dl_download():
        d, s = body(), load_settings()
        ids = [str(i) for i in (d.get("ids") or [])]
        if not ids:
            return _err("Select at least one file.")
        if prog.get()["status"] == "downloading":
            return _err("A download is already running.", 409)
        dest = clean_dest(d.get("download_path") or s["download_path"])
        if not ctx.usb.present():
            return _err("The USB drive was not found. Recordings are saved on the USB drive, so connect it first and press Start downloading again.")
        if engine.client is None or any(i not in engine.cache for i in ids):
            return _err("The list is out of date. Scan the files again.")
        s["download_path"] = dest
        save_settings(s)
        prog.reset()
        prog.set(status="downloading", total_files=len(ids), saved_to=dest)
        bus.info(f"Download Recording: downloading {len(ids)} file(s) to {dest}", tag="DOWNLOAD")
        threading.Thread(target=_download_worker, args=(ids, dest), daemon=True, name="tg-download").start()
        return jsonify({"ok": True})

    @app.get("/api/dl/progress")
    def dl_progress():
        return jsonify({"ok": True, "progress": prog.get()})

    @app.post("/api/dl/cancel")
    def dl_cancel():
        prog.cancel.set()
        return jsonify({"ok": True})

    @app.post("/api/dl/reset")
    def dl_reset():
        if prog.get()["status"] in ("done", "error", "idle"):
            prog.reset()
        return jsonify({"ok": True})
