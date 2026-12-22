"""Run-state bookkeeping used to tell the difference between graceful shutdown, power cut and crash."""
import logging
import time

from . import config
from .util import atomic_write_json, host_boot_time, now, read_json

log = logging.getLogger("state")


def load():
    return read_json(config.STATE_PATH, {}) or {}


def _write(d):
    try:
        atomic_write_json(config.STATE_PATH, d)
    except OSError as e:
        log.error("cannot write state file: %s", e)


def begin_run():
    """Called once at start-up. Returns the previous state (before overwriting it)."""
    prev = load()
    t = now()
    _write({"running": True, "clean_shutdown": False, "started_at": t, "last_heartbeat": t})
    return prev


def heartbeat():
    d = load()
    d["running"] = True
    d["last_heartbeat"] = now()
    _write(d)


def mark_clean_shutdown(reason):
    d = load()
    d.update({"running": False, "clean_shutdown": True, "shutdown_at": now(), "shutdown_reason": reason})
    _write(d)


def record_crash(text):
    try:
        atomic_write_json(config.CRASH_PATH, {"ts": now(), "text": str(text)[:1500]})
    except OSError:
        pass


def wait_time_sync(reference_ts, max_wait=120):
    """After a power cut the Pi clock can be wrong until NTP syncs. Wait (bounded) until
    the clock is later than the last known heartbeat."""
    if not reference_ts:
        return True
    waited = 0
    while now() <= reference_ts and waited < max_wait:
        time.sleep(2)
        waited += 2
    return now() > reference_ts


def analyze_previous(prev, current_ts):
    """Return a dict describing how the previous run ended."""
    if not prev:
        return {"kind": "first"}
    if prev.get("clean_shutdown"):
        since = prev.get("shutdown_at") or prev.get("last_heartbeat")
        return {"kind": "graceful", "since": since, "until": current_ts, "reason": prev.get("shutdown_reason", "")}
    last = prev.get("last_heartbeat") or prev.get("started_at")
    boot = host_boot_time()
    if boot and last and boot > last:
        return {"kind": "power_cut", "since": last, "until": current_ts}
    crash = read_json(config.CRASH_PATH, None)
    info = {"kind": "crash", "since": last, "until": current_ts}
    if crash and last and crash.get("ts", 0) >= last - 5:
        info["error"] = crash.get("text")
    return info
