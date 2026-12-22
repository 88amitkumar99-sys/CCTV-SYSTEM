"""Internet / cloud health tracking with alerts on state changes."""
import os
import socket
import threading

from . import ctx, db
from .logbus import bus
from .util import Worker, fmt_dt, fmt_duration, now


def _probes():
    """Hosts used to decide 'is the internet up'. CCTV_NET_PROBES="host:port,host:port" is for tests."""
    env = os.environ.get("CCTV_NET_PROBES", "").strip()
    if env:
        return [(h, int(p)) for h, p in (item.rsplit(":", 1) for item in env.split(",") if ":" in item)]
    return [("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443)]


PROBES = _probes()


def tcp_ok(host, port, timeout=3.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_internet():
    return any(tcp_ok(h, p) for h, p in PROBES)


class NetMonitor(Worker):
    def __init__(self):
        super().__init__("net-monitor", interval=15)
        self._lock = threading.Lock()
        self.internet_up = True
        self.internet_down_since = None
        self._down_row = None
        self.cloud_ok = True
        self.cloud_err = ""
        self.cloud_down_since = None
        self.cloud_checked = 0.0
        self.on_internet_restored = []        # callbacks

    # -- internet ----------------------------------------------------------
    def note_internet(self, up):
        cb = []
        with self._lock:
            if up == self.internet_up:
                return
            self.internet_up = up
            t = now()
            if not up:
                self.internet_down_since = t
                try:
                    self._down_row = db.downtime_add("internet", t)
                except Exception:  # noqa: BLE001
                    self._down_row = None
                bus.warn("Internet connection lost")
                ctx.alerts.send("No internet. Uploads are paused and new recordings are kept safe "
                                "(RAM / USB) until the connection returns.", key="net-down")
            else:
                since = self.internet_down_since or t
                self.internet_down_since = None
                if self._down_row:
                    try:
                        db.downtime_close(self._down_row, t)
                    except Exception:  # noqa: BLE001
                        pass
                    self._down_row = None
                dur = t - since
                bus.ok(f"Internet is back (was down for {fmt_duration(dur)})")
                if dur >= 60:
                    ctx.alerts.send(f"Internet is OK again. It was down from {fmt_dt(since)} to {fmt_dt(t)} "
                                    f"({fmt_duration(dur)}).")
                cb = list(self.on_internet_restored)
        for fn in cb:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

    # -- cloud API ---------------------------------------------------------
    def note_cloud(self, provider_label, ok, err=""):
        with self._lock:
            self.cloud_checked = now()
            if ok == self.cloud_ok:
                if not ok:
                    self.cloud_err = err
                return
            self.cloud_ok = ok
            t = now()
            if not ok:
                self.cloud_down_since = t
                self.cloud_err = err
                bus.error(f"Internet is OK but the {provider_label} API is not working: {err}")
                ctx.alerts.send(f"Internet is OK but the {provider_label} API is not working.\nReason: {err}",
                                key=f"cloud-down-{provider_label}")
            else:
                since = self.cloud_down_since or t
                self.cloud_down_since = None
                self.cloud_err = ""
                bus.ok(f"{provider_label} API is working again")
                ctx.alerts.send(f"{provider_label} API is working again. It was failing from "
                                f"{fmt_dt(since)} to {fmt_dt(t)}.")

    # -- worker ------------------------------------------------------------
    def tick(self):
        self.note_internet(check_internet())

    def status(self):
        return {
            "internet": self.internet_up,
            "internet_down_since": self.internet_down_since,
            "cloud_ok": self.cloud_ok,
            "cloud_error": self.cloud_err,
        }
