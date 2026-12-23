"""One ffmpeg process per camera. The stream is copied (no re-encoding) into MKV files that are cut on
wall-clock boundaries (e.g. 14:15, 14:30 ...) and written to RAM."""
import glob
import json
import logging
import os
import re
import subprocess
import threading
import time

from . import config, ctx, db, diag, media, onvif, pipeline
from .logbus import bus
from .util import Worker, fmt_clock, fmt_dt, fmt_duration, mask, now, safe_name

log = logging.getLogger("recorder")

MIN_FILE_BYTES = 20 * 1024


def resolve_url(cam):
    if cam["source"] == "onvif":
        url, _ = onvif.resolve_rtsp(cam["onvif"])
        return url
    return media.validate_url(cam.get("rtsp_url", ""))


_LIVE_RE = re.compile(r"_(\d{2})-(\d{2})-(\d{4})_(\d{2})-(\d{2})-(\d{2})-(AM|PM)$")


def live_name_pattern(cam_name):
    """Name of a file that is being recorded:  Cam_1_26-11-2026_11-24-00-PM.mkv  (camera, date, time with seconds, AM/PM).
    Like the old cambot, the recorder writes MPEG-TS (a crash or power cut leaves a playable file); when a file is
    complete it is turned into MKV (see pipeline.finalize_segment)."""
    return f"{safe_name(cam_name)}_%d-%m-%Y_%I-%M-%S-%p.mkv"


def _parse_open_ts(path, seen=None):
    """Epoch seconds (local time) when a live file was opened - read from its name."""
    stem = os.path.splitext(os.path.basename(path))[0]
    m = _LIVE_RE.search(stem)
    if m:
        try:
            h = int(m.group(4)) % 12 + (12 if m.group(7) == "PM" else 0)
            return int(time.mktime(time.strptime(
                f"{m.group(3)}-{m.group(2)}-{m.group(1)} {h:02d}:{m.group(5)}:{m.group(6)}", "%Y-%m-%d %H:%M:%S")))
        except ValueError:
            pass
    return int(os.path.getmtime(path))


def snap_to_boundary(open_ts, duration, first):
    """Files after the first one start on a clock boundary; ffmpeg only opens them at the next key-frame,
    so the real open time can be a few seconds late."""
    if first:
        return open_ts
    lt = time.localtime(open_ts)
    sod = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    boundary = open_ts - (sod % duration)
    return boundary if open_ts - boundary <= min(30, duration * 0.2) else open_ts


def recorder_signature(cam, duration):
    rec = ctx.cfg.get()["recording"]
    enc = rec.get("compress_level") if rec.get("compress") else None      # a change restarts ffmpeg
    return json.dumps([duration, cam.get("source"), cam.get("rtsp_url"), cam.get("onvif"),
                       cam.get("audio", True), enc, rec.get("record_to", "ram")], sort_keys=True)


class CameraRecorder(Worker):
    def __init__(self, cam_id, sig):
        super().__init__(f"rec-{cam_id}", interval=3)
        self.cam_id = cam_id
        self.sig = sig
        self.state = "connecting"            # connecting | recording | offline
        self.state_since = now()
        self.last_data = now()
        self.offline_alerted = False
        self.fail_count = 0
        self.last_error = ""
        self.proc = None
        self._tracked = set()
        self._seen = {}                      # live file path -> time it was first seen
        self.prefix = ""                     # camera name part of the live file names
        self.cur_url = ""
        self._announced_enc = None
        self._last_emoji = ("", 0.0)

    # -- helpers -----------------------------------------------------------
    def _cam_name(self):
        cam = ctx.cfg.camera(self.cam_id)
        return cam["name"] if cam else self.cam_id

    def _set_state(self, st):
        if st != self.state:
            self.state, self.state_since = st, now()

    def _live_files(self):
        files = [p for d in pipeline.live_dirs() for p in glob.glob(os.path.join(d, "*.mkv")) + glob.glob(os.path.join(d, "*.ts"))
                 if os.path.basename(p).startswith(self.prefix + "_") and _LIVE_RE.search(os.path.splitext(p)[0])]
        for p in files:
            self._seen.setdefault(p, now())
        return sorted(files, key=lambda p: (_parse_open_ts(p, self._seen.get(p)), p))

    def _check_offline(self):
        """Camera without data for 2 minutes -> offline alert (once); back online -> second alert."""
        t = now()
        if t - self.last_data >= config.CAMERA_OFFLINE_ALERT_SEC:
            self._set_state("offline")
            if not self.offline_alerted:
                self.offline_alerted = True
                nm = self._cam_name()
                bus.error(f"{nm} is offline (no video for {fmt_duration(t - self.last_data)})")
                why = f"\nReason: {self.last_error}" if self.last_error else ""
                threading.Thread(target=self._offline_alert, args=(nm, why), daemon=True).start()

    def _offline_alert(self, nm, why):
        ping = diag.ping_status(diag.host_of(self.cur_url))
        bus.warn(f"{nm}: {ping}", tag="CAMERA")
        ctx.alerts.send(f"{nm} is offline. No video since {fmt_dt(self.last_data)}.{why}\nCamera ping: {ping}")

    def _mark_data(self):
        t = now()
        if self.offline_alerted:
            nm = self._cam_name()
            bus.ok(f"{nm} is back online")
            ctx.alerts.send(f"{nm} is back online. It was offline from {fmt_dt(self.last_data)} to {fmt_dt(t)} "
                            f"({fmt_duration(t - self.last_data)}).")
            self.offline_alerted = False
        if self.state != "recording":
            if self.fail_count or self.state == "connecting":
                bus.ok(f"{self._cam_name()}: connected, recording")
            self.fail_count = 0
        self.last_data = t
        self.last_error = ""
        self._set_state("recording")

    # -- main cycle --------------------------------------------------------
    def tick(self):
        cam = ctx.cfg.camera(self.cam_id)
        if not cam or not cam["enabled"]:
            self.stop_event.set()
            return
        duration = config.duration_seconds(ctx.cfg.get())
        if not self.state == "offline":
            self._set_state("connecting")
        try:
            url = resolve_url(cam)
        except Exception as e:  # noqa: BLE001
            self._fail(f"cannot get the stream address: {mask(e)}")
            self.stop_event.wait(10)
            return
        self.cur_url = url
        self._run_ffmpeg(cam, url, duration)

    def _fail(self, reason):
        self.fail_count += 1
        self.last_error = reason
        if self.fail_count == 1 or self.fail_count % 10 == 0:
            bus.warn(f"{self._cam_name()}: connection problem - {reason} (retrying)")
        self._check_offline()

    def _run_ffmpeg(self, cam, url, duration):
        ldir = pipeline.live_dir()
        os.makedirs(ldir, exist_ok=True)
        self.prefix = safe_name(cam["name"])
        pattern = os.path.join(ldir, live_name_pattern(cam["name"]))
        # files left behind by an earlier run (stall, crash) are finished first, so that their names stay free
        self._process_files(cam, self._live_files(), False, duration, {}, False)
        # microphone switch of the camera: on = copy the audio track (if the camera has one), off = video only
        audio_map = ["-map", "0:a:0?"] if cam.get("audio", True) else ["-an"]
        # RAM holds MKV files only. MKV can keep the camera sound (G.711 etc.) as it is.
        rec = ctx.cfg.get()["recording"]
        if rec.get("compress") and rec.get("compress_level") in media.COMPRESS:
            # "Make videos smaller": the video is encoded WHILE it is recorded, so RAM never has to hold the big original
            vargs = media.live_encode_args(rec["compress_level"])
            if self._announced_enc != rec["compress_level"]:
                self._announced_enc = rec["compress_level"]
                bus.info(f"{cam['name']}: video is re-encoded while recording: {media.COMPRESS_NAMES[rec['compress_level']]}")
        else:
            vargs = ["-c:v", "copy"]
            self._announced_enc = None
        codec_args = [*vargs, "-c:a", "copy"] if cam.get("audio", True) else vargs
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", *media.input_args(url),
               "-fflags", "+genpts", "-i", url, "-map", "0:v:0", *audio_map, *codec_args,
               "-f", "segment", "-segment_time", str(duration), "-segment_atclocktime", "1",
               "-segment_format", "matroska", "-reset_timestamps", "1", "-strftime", "1", pattern]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, text=True, errors="replace")
        except OSError as e:
            self._fail(f"cannot start ffmpeg: {e}")
            return
        proc = self.proc
        errs = []
        threading.Thread(target=self._read_stderr, args=(proc, errs), daemon=True).start()
        started = now()
        sizes = {}                                  # path -> (size, last growth time)
        first_in_run = True
        while True:
            rc = proc.poll()
            running = rc is None
            files = self._live_files()
            self._process_files(cam, files, running, duration, sizes, first_in_run)
            if files:
                first_in_run = False
            if not running:
                break
            if self.stop_event.is_set() or ctx.shutting_down.is_set():
                self._graceful_stop(proc)
                continue
            # stall / connect timeout detection
            cur = files[-1] if files else None
            if cur is None and now() - started > 45:
                bus.warn(f"{self._cam_name()}: no video received for 45 s - restarting the connection")
                self.last_error = "no video received from the camera"
                proc.kill()
            elif cur is not None:
                size, grown = sizes.get(cur, (0, now()))
                if now() - grown > 30:
                    bus.warn(f"{self._cam_name()}: stream stalled for 30 s - restarting the connection")
                    self.last_error = "stream stalled"
                    proc.kill()
            self._check_offline()
            self.stop_event.wait(1)
        # ffmpeg ended: every remaining file is complete now
        self._process_files(cam, self._live_files(), False, duration, sizes, False)
        if not (self.stop_event.is_set() or ctx.shutting_down.is_set()):
            tail = (errs[-1] if errs else "").strip()
            self._fail(f"ffmpeg stopped ({mask(tail)[:160] or 'connection lost'})")
        self.proc = None

    def _read_stderr(self, proc, errs):
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                errs.append(line)
                del errs[:-20]
                bus.raw(f"ffmpeg:{self.cam_id}", line)
                if diag.is_problem_line(line):
                    self._emoji_line(line)

    def _emoji_line(self, line):
        """One readable emoji log line per kind of ffmpeg problem (not repeated every second)."""
        level, text = diag.ffmpeg_message(line)
        t = now()
        if text == self._last_emoji[0] and t - self._last_emoji[1] < 60:
            return
        self._last_emoji = (text, t)
        getattr(bus, level)(f"{self._cam_name()}: {text}", tag="FFMPEG")

    def _graceful_stop(self, proc):
        try:
            proc.stdin.write("q")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
        for _ in range(80):
            if proc.poll() is not None:
                return
            time.sleep(0.1)
        proc.terminate()
        time.sleep(2)
        if proc.poll() is None:
            proc.kill()

    # -- files -------------------------------------------------------------
    def _process_files(self, cam, files, running, duration, sizes, first_in_run):
        for i, path in enumerate(files):
            fid = f"{self.cam_id}_{_parse_open_ts(path, self._seen.get(path))}"
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            prev = sizes.get(path)
            if prev is None or size > prev[0]:
                sizes[path] = (size, now())
                if size > 0:
                    self._mark_data()
            is_last = i == len(files) - 1
            open_ts = _parse_open_ts(path, self._seen.get(path))
            is_first = first_in_run and i == 0
            if fid not in self._tracked:
                self._tracked.add(fid)
                start = snap_to_boundary(open_ts, duration, is_first)
                pipeline.track(fid, "Recording started", camera=cam["name"], name="(recording...)",
                               start_ts=start, status="recording")
            if is_last and running:
                continue                              # still being written
            # complete -> give it its final name
            start = snap_to_boundary(open_ts, duration, is_first)
            if not is_last:
                nxt = _parse_open_ts(files[i + 1], self._seen.get(files[i + 1]))
                end = snap_to_boundary(nxt, duration, False)
            else:
                end = int(os.path.getmtime(path))
            if end <= start:
                end = max(start + 1, int(os.path.getmtime(path)))
            if size < MIN_FILE_BYTES:
                bus.raw(f"rec:{self.cam_id}", f"discarding tiny file {os.path.basename(path)} ({size} bytes)")
                try:
                    os.remove(path)
                except OSError:
                    pass
                pipeline.track(fid, "Discarded (no usable video)", status="dropped")
                sizes.pop(path, None)
                continue
            try:
                pipeline.finalize_segment(cam, path, fid, start, end)
            except Exception as e:  # noqa: BLE001
                bus.error(f"{cam['name']}: could not store recording: {mask(e)}")
            sizes.pop(path, None)
            self._seen.pop(path, None)
            self._tracked.discard(fid)


class ScheduleTick(Worker):
    """Starts / stops a camera when its recording schedule window (Recording Config) begins or ends."""

    def __init__(self):
        super().__init__("schedule", interval=20)

    def tick(self):
        cfg = ctx.cfg.get()
        if any((config.cam_schedule(c, cfg) or {}).get("enabled") for c in cfg["cameras"]):
            ctx.recorders.sync()


class RecorderManager:
    def __init__(self):
        self.recs = {}
        self._lock = threading.RLock()

    def sync(self):
        """Start / stop / restart recorders so they match the configuration."""
        with self._lock:
            if ctx.shutting_down.is_set():
                return
            cfg = ctx.cfg.get()
            dur = config.duration_seconds(cfg)
            wanted = {c["id"]: c for c in cfg["cameras"] if c["enabled"] and config.in_schedule(config.cam_schedule(c, cfg))}
            for cid in list(self.recs):
                r = self.recs[cid]
                if cid not in wanted or r.sig != recorder_signature(wanted[cid], dur) or not r.is_alive():
                    r.stop()
                    r.join(timeout=20)
                    del self.recs[cid]
            for cid, cam in wanted.items():
                if cid not in self.recs:
                    r = CameraRecorder(cid, recorder_signature(cam, dur))
                    self.recs[cid] = r
                    r.start()
                    bus.info(f"{cam['name']}: recording started")
        self.reap_stale()

    def reap_stale(self):
        """Close 'Recording' rows of cameras that are no longer recording."""
        with self._lock:
            active = set()
            for r in self.recs.values():
                active |= set(getattr(r, "_tracked", ()))
        try:
            db.close_stale_recordings(active)
        except Exception:  # noqa: BLE001
            pass

    def sync_async(self):
        threading.Thread(target=self.sync, daemon=True, name="recorder-sync").start()

    def stop_all(self):
        with self._lock:
            recs = list(self.recs.values())
            self.recs = {}
        for r in recs:
            r.stop()
        for r in recs:
            r.join(timeout=25)

    def status(self, cam_id, enabled=True):
        if not enabled:
            return {"state": "off", "since": None, "error": ""}
        cam = ctx.cfg.camera(cam_id)
        if cam and not config.in_schedule(config.cam_schedule(cam, ctx.cfg.get())):
            return {"state": "scheduled", "since": None, "error": ""}
        r = self.recs.get(cam_id)
        if not r:
            return {"state": "connecting", "since": None, "error": ""}
        return {"state": r.state, "since": r.state_since, "error": r.last_error if r.state != "recording" else ""}
