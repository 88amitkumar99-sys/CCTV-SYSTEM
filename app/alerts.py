"""Telegram alert queue. Alerts that cannot be delivered (no internet, API down) are kept on disk
and delivered later, with the time the event happened."""
import logging
import threading
import time

from . import config, ctx
from .logbus import bus
from .providers import telegram
from .util import Worker, atomic_write_json, fmt_dt, now, read_json

log = logging.getLogger("alerts")

MAX_QUEUE = 100


class AlertManager(Worker):
    def __init__(self):
        super().__init__("alerts", interval=5)
        self._lock = threading.Lock()
        self._queue = read_json(config.ALERT_QUEUE_PATH, []) or []
        self._last_key = {}

    def _persist(self):
        try:
            atomic_write_json(config.ALERT_QUEUE_PATH, self._queue)
        except OSError:
            pass

    def send(self, text, key=None, min_interval=0, at=None):
        """Queue an alert. `key` + `min_interval` suppress repeats of the same alert."""
        t = at or now()
        if key and min_interval:
            last = self._last_key.get(key, 0)
            if t - last < min_interval:
                return
            self._last_key[key] = t
        with self._lock:
            self._queue.append({"ts": t, "text": text})
            self._queue = self._queue[-MAX_QUEUE:]
            self._persist()
        self.wake.set()

    # -- delivery ----------------------------------------------------------
    def tick(self):
        with self._lock:
            if not self._queue:
                return
            item = self._queue[0]
        tg = ctx.cfg.get()["telegram"]
        if not tg.get("bot_token") or not tg.get("chat_id"):
            return                      # keep alerts until Telegram is configured
        age = now() - item["ts"]
        text = item["text"]
        if age > 90:
            text += f"\n(event time: {fmt_dt(item['ts'])})"
        try:
            telegram.send_message(tg["bot_token"], tg["chat_id"], text)
        except telegram.TelegramError as e:
            if e.fatal:
                bus.warn(f"Telegram alert could not be delivered: {e}", tag="ALERT")
                with self._lock:             # drop permanently-failing alerts
                    self._queue.pop(0)
                    self._persist()
            elif e.retry_after:
                time.sleep(min(e.retry_after, 30))
            return
        with self._lock:
            if self._queue and self._queue[0] is item:
                self._queue.pop(0)
            self._persist()
        if self._queue:
            self.wake.set()
            time.sleep(1.1)             # stay below Telegram's per-chat rate limit
