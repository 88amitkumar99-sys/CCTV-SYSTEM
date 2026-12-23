"""ffmpeg / ffprobe helpers: stream test, thumbnails, MKV -> streamable MP4 (+ size based splitting)."""
import json
import logging
import os
import re
import subprocess
import threading

from .logbus import bus
from .util import mask

log = logging.getLogger("media")

ALLOW_ANY_URL = os.environ.get("CCTV_ALLOW_ANY_URL") == "1"      # only used by the automated tests
_children = set()
_children_lock = threading.Lock()


def validate_url(url):
    url = (url or "").strip()
    if not url:
        raise ValueError("Please enter an RTSP URL")
    if ALLOW_ANY_URL:
        return url
    if not re.match(r"^rtsps?://", url, re.I):
        raise ValueError("The URL must start with rtsp://")
    return url


def input_args(url):
    """ffmpeg input options for a camera URL."""
    if url.lower().startswith("rtsp"):
        return ["-rtsp_transport", "tcp", "-timeout", "15000000"]
    return ["-re", "-stream_loop", "-1"]          # (tests only) loop a local file in real time


def _register(p):
    with _children_lock:
        _children.add(p)


def _unregister(p):
    with _children_lock:
        _children.discard(p)


def kill_children():
    with _children_lock:
        procs = list(_children)
    for p in procs:
        try:
            p.kill()
        except OSError:
            pass


def run_ff(cmd, timeout):
    """Run ffmpeg/ffprobe; returns (returncode, stdout, stderr). Killed on timeout / shutdown."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             errors="replace")
    except FileNotFoundError:
        return 127, "", f"{cmd[0]} is not installed"
    _register(p)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return 124, out, "timeout"
    finally:
        _unregister(p)
    return p.returncode, out, err


# ------------------------------------------------------------------ probing
def probe_stream(url, timeout=18):
    """Quick check that an RTSP stream works. Returns a dict, raises RuntimeError with a readable reason."""
    url = validate_url(url)
    opts = input_args(url) if url.lower().startswith("rtsp") else []      # (local files only in tests)
    rc, out, err = run_ff(["ffprobe", "-v", "error", *opts, "-print_format", "json",
                           "-show_streams", url], timeout)
    if rc != 0:
        raise RuntimeError(_friendly(err))
    try:
        streams = json.loads(out).get("streams", [])
    except ValueError:
        raise RuntimeError("The camera answered, but the stream could not be read")
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v:
        raise RuntimeError("Connected, but the camera has no video stream")
    return {"video": f"{v.get('codec_name', '?').upper()} {v.get('width', '?')}x{v.get('height', '?')}",
            "audio": a.get("codec_name", "").upper() if a else "none",
            "width": v.get("width"), "height": v.get("height")}


def _friendly(err):
    e = mask(err or "").lower()
    if "401" in e or "unauthorized" in e:
        return "Wrong username or password (401 Unauthorized)"
    if "404" in e or "not found" in e:
        return "Stream path not found (404). Check the RTSP URL path"
    if "timed out" in e or "timeout" in e:
        return "Timed out. Camera not reachable or wrong IP / port"
    if "refused" in e:
        return "Connection refused. Check the IP address and port"
    if "no route" in e or "unreachable" in e:
        return "Camera not reachable on the network"
    if "invalid data" in e:
        return "The address answered, but it is not a valid RTSP stream"
    lines = [l for l in mask(err or "").strip().splitlines() if l.strip()]
    return lines[-1][:200] if lines else "Could not open the stream"


def probe_file(path):
    rc, out, err = run_ff(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                           "-show_format", path], 60)
    info = {"duration": None, "width": None, "height": None, "vcodec": None, "acodec": None}
    if rc != 0:
        return info
    try:
        j = json.loads(out)
    except ValueError:
        return info
    for s in j.get("streams", []):
        if s.get("codec_type") == "video" and not info["vcodec"]:
            info.update(vcodec=s.get("codec_name"), width=s.get("width"), height=s.get("height"))
        elif s.get("codec_type") == "audio" and not info["acodec"]:
            info["acodec"] = s.get("codec_name")
    try:
        info["duration"] = float(j.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        pass
    return info


def make_thumbnail(path, out, at=2.0):
    """Thumbnail of the frame at ~2 s (Telegram: JPEG, max 320 px, < 200 kB)."""
    for t in (at, 0.0):
        run_ff(["ffmpeg", "-y", "-v", "error", "-ss", f"{t}", "-i", path, "-frames:v", "1",
                "-vf", "scale='min(320,iw)':-2", "-q:v", "6", out], 60)
        if os.path.exists(out) and 0 < os.path.getsize(out) < 200 * 1024:
            return True
    return False


# ------------------------------------------------------------------ TS -> MKV
def ts_to_mkv(src, dst):
    """Copy the streams of a finished MPEG-TS recording into a Matroska file (no re-encoding)."""
    tmp = dst + ".part"
    rc, _, err = run_ff(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0", "-c", "copy", "-f", "matroska", tmp],
                        max(120, int(os.path.getsize(src) / (1024 * 1024)) * 2))
    if rc != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
        _cleanup([tmp])
        raise RuntimeError(f"ffmpeg failed: {mask(err)[-300:]}")
    os.replace(tmp, dst)


# ------------------------------------------------------------------ MKV -> smaller MKV parts
def split_mkv(src, out_dir, base, limit_bytes, hint_duration=None):
    """Cut a big MKV into MKV parts of at most `limit_bytes` (stream copy, cut on key-frames).
    A file that already fits is returned untouched: [src]. Parts: <base>_part 1_3.mkv ..."""
    size = os.path.getsize(src)
    if size <= limit_bytes * 0.93:
        return [src]
    info = probe_file(src)
    dur = info["duration"] or hint_duration or 0
    timeout = max(180, int(size / (1024 * 1024)) * 4)
    os.makedirs(out_dir, exist_ok=True)
    for factor in (0.98, 0.94, 0.88, 0.80, 0.70, 0.60, 0.45):
        seg_time = max(2.0, dur * (limit_bytes * factor) / size) if dur else 120 * factor
        pattern = os.path.join(out_dir, f".{base}.tmp%03d.mkv")
        rc, _, err = run_ff(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0", "-c", "copy",
                             "-f", "segment", "-segment_time", f"{seg_time:.2f}", "-segment_format", "matroska",
                             "-reset_timestamps", "1", "-segment_start_number", "1", pattern], timeout)
        parts = sorted(os.path.join(out_dir, f) for f in os.listdir(out_dir)
                       if f.startswith(f".{base}.tmp") and f.endswith(".mkv"))
        if rc != 0 or not parts:
            _cleanup(parts)
            raise RuntimeError(f"ffmpeg failed: {mask(err)[-300:]}")
        if all(os.path.getsize(p) <= limit_bytes for p in parts):
            n = len(parts)
            finals = []
            for i, p in enumerate(parts, 1):
                final = os.path.join(out_dir, f"{base}_part {i}_{n}.mkv") if n > 1 else os.path.join(out_dir, f"{base}.mkv")
                os.replace(p, final)
                finals.append(final)
            return finals
        _cleanup(parts)
    raise RuntimeError("Could not split the recording below the size limit")


# ------------------------------------------------------------------ MKV -> MP4 parts
# video re-encoding levels (smaller files; the Pi 3 needs a long time for this, it is OFF by default)
COMPRESS = {
    "light":  ["-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p"],
    "medium": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "33", "-pix_fmt", "yuv420p"],
    "strong": ["-c:v", "libx265", "-preset", "veryfast", "-crf", "32", "-pix_fmt", "yuv420p", "-tag:v", "hvc1"],
}


def live_encode_args(level):
    """Video encoding while recording (must keep up with the camera, so the fastest preset), key frame every 2 s."""
    a = list(COMPRESS[level])
    a[a.index("-preset") + 1] = "ultrafast"
    return a + ["-force_key_frames", "expr:gte(t,n_forced*2)"]


COMPRESS_NAMES = {
    "light": "H.264 (libx264, CRF 28)",
    "medium": "H.264 (libx264, CRF 33)",
    "strong": "H.265 / HEVC (libx265, CRF 32)",
}


def _codec_args(info, compress=None):
    args = ["-map", "0:v:0"]
    if info["acodec"]:
        args += ["-map", "0:a:0"]
    if compress in COMPRESS:
        args += COMPRESS[compress]
    else:
        args += ["-c:v", "copy"]
        if info["vcodec"] in ("hevc", "h265"):
            args += ["-tag:v", "hvc1"]
    if info["acodec"]:
        if info["acodec"] in ("aac", "mp3"):
            args += ["-c:a", "copy"]
        else:                                     # pcm_alaw / pcm_mulaw / g726 ... are not valid in MP4
            args += ["-c:a", "aac", "-b:a", "64k"]
    return args


def _cleanup(paths):
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


def make_mp4_parts(src, out_dir, base, limit_bytes, hint_duration=None, compress=None):
    """Convert `src` (MKV) to streamable MP4 file(s) that are each <= limit_bytes.
    No re-encoding of video unless `compress` ("light"/"medium"/"strong") is given. Parts are cut on key-frames, so they are playable on their own:
    every part is filled up to (almost) the limit and the last part holds the rest.
    Returns the list of final part paths: <base>.mp4 or <base>_part 1_3.mp4 ..."""
    info = probe_file(src)
    size = os.path.getsize(src)
    if not info["vcodec"]:
        raise RuntimeError("The recording has no readable video stream")
    dur = info["duration"] or hint_duration or 0
    common = _codec_args(info, compress) + ["-avoid_negative_ts", "make_zero"]
    timeout = max(180, int(size / (1024 * 1024)) * 4)
    if compress in COMPRESS:                       # re-encoding is much slower than copying
        timeout = max(1800, int((dur or 900) * 6))
    os.makedirs(out_dir, exist_ok=True)

    # 1) fits in one part?
    if size <= limit_bytes * 0.93:
        tmp = os.path.join(out_dir, f".{base}.tmp.mp4")
        rc, _, err = run_ff(["ffmpeg", "-y", "-v", "error", "-i", src, *common,
                             "-movflags", "+faststart", "-f", "mp4", tmp], timeout)
        if rc == 0 and os.path.exists(tmp) and 0 < os.path.getsize(tmp) <= limit_bytes:
            final = os.path.join(out_dir, f"{base}.mp4")
            os.replace(tmp, final)
            return [final]
        _cleanup([tmp])
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed: {mask(err)[-300:]}")

    # 2) split: fill each part up to `factor` x limit, shrink the factor if a part is too big
    for factor in (0.98, 0.94, 0.88, 0.80, 0.70, 0.60, 0.45):
        seg_time = max(2.0, dur * (limit_bytes * factor) / size) if dur else 120 * factor
        pattern = os.path.join(out_dir, f".{base}.tmp%03d.mp4")
        rc, _, err = run_ff(["ffmpeg", "-y", "-v", "error", "-i", src, *common,
                             "-f", "segment", "-segment_time", f"{seg_time:.2f}",
                             "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart",
                             "-reset_timestamps", "1", "-segment_start_number", "1", pattern], timeout)
        parts = sorted(os.path.join(out_dir, f) for f in os.listdir(out_dir)
                       if f.startswith(f".{base}.tmp") and f.endswith(".mp4"))
        if rc != 0 or not parts:
            _cleanup(parts)
            raise RuntimeError(f"ffmpeg failed: {mask(err)[-300:]}")
        if all(os.path.getsize(p) <= limit_bytes for p in parts):
            n = len(parts)
            finals = []
            for i, p in enumerate(parts, 1):
                final = os.path.join(out_dir, f"{base}_part {i}_{n}.mp4") if n > 1 else \
                    os.path.join(out_dir, f"{base}.mp4")
                os.replace(p, final)
                finals.append(final)
            return finals
        _cleanup(parts)
    raise RuntimeError("Could not split the recording below the size limit")
