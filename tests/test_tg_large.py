"""Telegram: bot up to 50 MB, own account above (fake telethon):  python3 -m unittest tests.test_tg_large -v"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="cctv-tgl-")
os.environ.update(DATA_DIR=TMP + "/data", RAM_DIR=TMP + "/ram", USB_ROOT=TMP + "/usb")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(HERE, "fake_telethon"))

import telethon  # noqa: E402  (the fake one)
from app import config, ctx, downloader as dl  # noqa: E402
from app.providers.transfer import Cancelled, Transfer  # noqa: E402


class Large(unittest.TestCase):
    def setUp(self):
        os.makedirs(config.DATA_DIR, exist_ok=True)
        ctx.cfg = config.ConfigStore()
        ctx.cfg.update(lambda c: c["telegram"].update(chat_id="12345", bot_token="t"))
        dl.save_settings({"api_id": "1", "api_hash": "h", "phone": "+91", "chat_target": "", "download_path": TMP})
        dl.engine.reset(remove_session=False) if hasattr(dl.engine, "reset") else None
        telethon.STATE.update(authorized=True, calls=[])
        self.f = os.path.join(TMP, "big.mp4")
        with open(self.f, "wb") as fh:
            fh.write(b"x" * 100000)

    def test_sends_with_account(self):
        t = Transfer("big", 0)
        dl.send_large_file(self.f, "cap", None, 10, 640, 480, t)
        self.assertEqual(t.sent, 100000)
        calls = [c for c in telethon.STATE["calls"] if c[0] == "send_file"]
        self.assertEqual(calls[0][1:], (12345, "big.mp4", "cap"))

    def test_not_signed_in(self):
        telethon.STATE["authorized"] = False
        with self.assertRaises(dl.DownloaderError):
            dl.send_large_file(self.f, "cap", None, 10, 640, 480, Transfer("big", 0))

    def test_cancel(self):
        t = Transfer("big", 0)
        t.cancel("user")
        with self.assertRaises(Cancelled):
            dl.send_large_file(self.f, "cap", None, 10, 640, 480, t)


if __name__ == "__main__":
    unittest.main()
