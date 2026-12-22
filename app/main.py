"""CCTV-SYSTEM entry point: start services, run the web server, shut down gracefully."""
import logging
import os
import signal
import sys
import threading
import time

from . import config, ctx, db, diag, media, pipeline, state
from .alerts import AlertManager
from .auth import Auth
from .logbus import bus, install_logging
from .netmon import NetMonitor
from .recorder import RecorderManager
from .uploader import Uploader
from .usbmgr import Usb, UsbScheduler
from .util import Worker, fmt_dt, fmt_duration, now

log = logging.getLogger("main")


class Heartbeat(Worker):
    def __init__(self):
        super().__init__("heartbeat", interval=config.HEARTBEAT_SEC)

    def tick(self):
        state.heartbeat()


class Housekeeping(Worker):
    def __init__(self):
        super().__init__("housekeeping", interval=3600)

    def tick(self):
        db.prune()


def _excepthooks():
    def hook(exc_type, exc, tb):
        state.record_crash(f"{exc_type.__name__}: {exc}")
        log.critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = hook

    def thook(args):
        state.record_crash(f"{args.exc_type.__name__}: {args.exc_value}")
        log.critical("Uncaught exception in thread %s", getattr(args.thread, "name", "?"),
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = thook


def announce_previous_run(prev):
    """Tell the user how the last run ended (graceful shutdown / power cut / crash)."""
    info = state.analyze_previous(prev, now())
    kind = info["kind"]
    if kind == "first":
        bus.info("CCTV-SYSTEM started for the first time")
        return
    since, until = info.get("since"), info.get("until")
    if since:
        try:
            db.downtime_close_open("internet", since)
        except Exception:  # noqa: BLE001
            pass
    if since and until and until > since:               # kept for the "Down time history" on the Live Logs page
        try:
            db.downtime_add({"graceful": "graceful", "power_cut": "power"}.get(kind, "power"), since, until,
                            "crash / unexpected stop" if kind == "crash" else "")
        except Exception:  # noqa: BLE001
            log.exception("could not store down time")
    span = f"from {fmt_dt(since)} to {fmt_dt(until)} ({fmt_duration(until - since)})" if since else ""
    jr = diag.journal_summary()
    if jr:
        for ln in jr[1]:
            (bus.ok if jr[0] else bus.warn)(f"Previous shutdown: {ln}")
    diag.j_reset()
    jtxt = ("\n" + "\n".join(jr[1])) if jr else ""
    if kind == "graceful":
        bus.info(f"Started after a graceful shutdown ({span})")
        ctx.alerts.send(f"Graceful shutdown. CCTV-SYSTEM was off {span}.{jtxt}")
    elif kind == "power_cut":
        bus.error(f"Started after a power cut ({span})")
        ctx.alerts.send(f"Power cut. CCTV-SYSTEM was off {span}.\nRecordings that were only in RAM at that "
                        f"moment could not be saved.{jtxt}")
    else:
        extra = f"\nError: {info['error']}" if info.get("error") else ""
        bus.error(f"Started after a crash ({span})")
        ctx.alerts.send(f"Crash. CCTV-SYSTEM stopped unexpectedly and was restarted. Down {span}.{extra}")


def graceful_shutdown(reason):
    """Stop recording, cancel the upload and save everything that is still in RAM to the USB drive."""
    if ctx.shutting_down.is_set():
        return
    ctx.shutting_down.set()
    diag.j_reset()
    diag.j_write("START", int(now()), reason)
    state.mark_clean_shutdown(reason)            # marked first: even if we are killed later it was a shutdown
    bus.warn(f"Shutdown requested ({reason}) - saving recordings")
    try:
        if ctx.uploader:
            ctx.uploader.cancel_current("shutdown")
            ctx.uploader.stop()
        if ctx.preparer:
            ctx.preparer.stop()
        media.kill_children()                    # abort running conversions / probes
        if ctx.recorders:
            ctx.recorders.stop_all()             # live files are closed and land in PENDING
        if ctx.uploader:
            ctx.uploader.join(timeout=10)
        diag.j_write("SAVING", "RAM-to-USB")
        moved, lost = pipeline.sweep_ram_to_usb()
        diag.j_write("SAVED" if not lost else "FAILED", "RAM-to-USB", moved, lost)
        if moved:
            bus.ok(f"{moved} file(s) saved to the USB drive; they are uploaded after the next start")
        if lost:
            bus.error(f"{lost} file(s) could not be saved (USB drive missing)")
    except Exception:  # noqa: BLE001
        log.exception("error during shutdown")
    diag.j_write("DONE", int(now()))
    bus.info("CCTV-SYSTEM stopped")


def create_services():
    ctx.cfg = config.ConfigStore()
    ctx.auth = Auth()
    ctx.alerts = AlertManager()
    ctx.net = NetMonitor()
    ctx.usb = Usb()
    ctx.recorders = RecorderManager()
    ctx.preparer = pipeline.Preparer()
    ctx.uploader = Uploader()


def serve(app):
    port = config.PORT
    try:
        from waitress import create_server
        server = create_server(app, host="0.0.0.0", port=port, threads=24, ident="CCTV-SYSTEM")
        log.info("Web panel (waitress) on port %s", port)
        server.run()
    except ImportError:
        log.warning("waitress not installed - using Flask's built-in server")
        app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)


def main():
    install_logging()
    _excepthooks()
    ctx.started_at = now()
    os.makedirs(config.DATA_DIR, exist_ok=True)
    config.ensure_ram_dirs()
    db.init()
    bus.preload(db.get_logs(0, 300))             # show what happened before this start
    create_services()

    prev = state.begin_run()
    # The "Setup" button belongs to the very first start only. Any later start (restart, reboot,
    # power cut) already counts as "set up", even if the button was never pressed.
    if prev and not ctx.cfg.get()["first_run_done"]:
        ctx.cfg.update(lambda c: c.update(first_run_done=True))
    # after a power cut the Pi clock may be wrong until NTP has synced
    if prev and prev.get("last_heartbeat"):
        if not state.wait_time_sync(prev["last_heartbeat"], max_wait=120):
            bus.warn("System clock is not synchronised yet; continuing anyway")

    for svc in (ctx.alerts, ctx.net, ctx.preparer, ctx.uploader, UsbScheduler(), Heartbeat(), Housekeeping()):
        svc.start()
    announce_previous_run(prev)
    ctx.recorders.sync()
    from .recorder import ScheduleTick
    ScheduleTick().start()
    from .cleaner import UsbCleaner
    UsbCleaner().start()

    from .web import create_app
    app = create_app()

    def on_signal(signum, _frame):
        name = signal.Signals(signum).name
        threading.Thread(target=lambda: (graceful_shutdown(f"stop signal ({name})"), os._exit(0)),
                         daemon=False).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    bus.info("CCTV-SYSTEM is running")
    serve(app)


if __name__ == "__main__":
    main()
