"""Slow-upload rules (timers are shrunk so the test runs in ~20 s):  python3 tests/test_slow.py

Real values:  slow = below 30 KB/s; progress sampled after 5 and 10 minutes; less than 10 % gained -> cancel,
more than 10 % -> 10 more minutes, then cancel; 4 files waiting in RAM while slow -> park them on USB.
"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATA_DIR", "/tmp/cctv-unit-data")
os.environ.setdefault("RAM_DIR", "/tmp/cctv-unit-ram")

from app import config, pipeline, uploader  # noqa: E402


class FakeTransfer:
    def __init__(self, speed, pct):
        self._speed, self._pct = speed, pct
        self.t0 = time.time()
        self.cancel_reason = None

    def speed(self, window=30):
        return self._speed

    def percent(self):
        return self._pct(time.time() - self.t0)

    def cancel(self, reason):
        self.cancel_reason = reason


class Item:
    path = "/ram/x.mp4"
    name = "x.mp4"


class SlowRules(unittest.TestCase):
    def setUp(self):
        self._saved = (config.SLOW_CHECK1_SEC, config.SLOW_CHECK2_SEC, config.SLOW_EXTRA_SEC)
        config.SLOW_CHECK1_SEC, config.SLOW_CHECK2_SEC, config.SLOW_EXTRA_SEC = 4, 8, 8
        self._list, self._save = pipeline.list_items, pipeline.save_all_pending_to_usb
        self.parked = []
        pipeline.list_items = lambda d: []
        pipeline.save_all_pending_to_usb = lambda exclude=None, reason="": self.parked.append(reason) or 4

    def tearDown(self):
        config.SLOW_CHECK1_SEC, config.SLOW_CHECK2_SEC, config.SLOW_EXTRA_SEC = self._saved
        pipeline.list_items, pipeline.save_all_pending_to_usb = self._list, self._save

    def _run(self, tr, wait):
        mon = uploader.SlowMonitor(tr, Item())
        mon.start()
        end = time.time() + wait
        while time.time() < end and tr.cancel_reason is None:
            time.sleep(0.2)
        mon.stop()
        mon.join(5)
        return tr.cancel_reason

    def test_all_rules(self):
        results = {}

        def stalled():                 # 30 KB/s but no real progress -> cancelled after the 2nd sample
            results["stalled"] = self._run(FakeTransfer(10_000, lambda t: 20.0), 30)

        def creeping():                # gains 12 % in the window -> gets extra time -> still unfinished -> cancelled
            results["creeping"] = self._run(FakeTransfer(10_000, lambda t: min(99, 10 + 3 * t)), 40)

        def healthy():                 # fast upload -> never touched
            results["healthy"] = self._run(FakeTransfer(500_000, lambda t: 50.0), 12)

        threads = [threading.Thread(target=f) for f in (stalled, creeping, healthy)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results["stalled"], "slow-stalled")
        self.assertEqual(results["creeping"], "slow-timeout")
        self.assertIsNone(results["healthy"])

    def test_waiting_files_are_parked_on_usb(self):
        class Other(Item):
            path = "/ram/other.mp4"
        pipeline.list_items = lambda d: [Other() for _ in range(config.SLOW_PENDING_FILES)]
        self._run(FakeTransfer(10_000, lambda t: 20.0), 7)
        self.assertTrue(self.parked, "waiting files should have been moved to USB")
        self.assertIn("slow internet", self.parked[0])

    def test_few_waiting_files_stay_in_ram(self):
        class Other(Item):
            path = "/ram/other.mp4"
        pipeline.list_items = lambda d: [Other() for _ in range(config.SLOW_PENDING_FILES - 1)]
        self._run(FakeTransfer(10_000, lambda t: 20.0), 6)
        self.assertFalse(self.parked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
