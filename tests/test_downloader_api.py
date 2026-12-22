"""Download Recording API against a fake telethon:  python3 -m unittest tests.test_downloader_api -v"""
import datetime
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="cctv-dl-")
os.environ.update(DATA_DIR=TMP + "/data", RAM_DIR=TMP + "/ram", USB_ROOT=TMP + "/usb", CCTV_USB_ASSUME_PRESENT="1")
os.makedirs(TMP + "/usb", exist_ok=True)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(HERE, "fake_telethon"))

import telethon  # noqa: E402  (the fake one)
from app import config, ctx, db, downloader as dl  # noqa: E402
from app.auth import Auth  # noqa: E402

dl.RETRY_WAITS = (0.1, 0.1)
from app import usbmgr  # noqa: E402
usbmgr.ASSUME_PRESENT = True                    # other test modules may have imported the app before the env var was set
os.makedirs(config.USB_ROOT, exist_ok=True)


def build():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    config.ensure_ram_dirs()
    db.init()
    ctx.cfg = config.ConfigStore()
    ctx.auth = Auth()
    from app.usbmgr import Usb
    ctx.usb = Usb()
    from app.web import create_app
    return create_app().test_client()


def M(mid, name, size=1000, cap="", day=22):
    return telethon.Msg(mid, name, size, cap, datetime.datetime(2026, 11, day, 12, 0, tzinfo=datetime.timezone.utc))


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = build()

    def setUp(self):
        telethon.STATE.update(authorized=False, need_2fa=False, fail_ids={}, slow=0.0, messages=[
            M(1, "cam_1_2026-11-22_02-18-45-AM_to_02-21-00-AM.mkv", 4000),
            M(2, "cam_1_2026-11-22_02-18-45-PM_to_02-21-00-PM.mp4", 3000),
            M(3, "cam_1_2026-11-22_05-00-00-PM_to_05-15-00-PM_part1of2.mp4", 2000),
            M(4, "", 1500, "CAM2 7:00 AM to 7:15 AM\n22:11:26", 22),
            M(5, "holiday.mp4", 100),
            M(6, "cam_1_2026-11-10_01-00-00-AM_to_01-15-00-AM.mp4", 500, day=10),
        ])

    def j(self, method, url, **body):
        r = getattr(self.c, method)(url, json=body) if method != "get" else self.c.get(url)
        return r.get_json()

    def login(self, need_2fa=False):
        telethon.STATE["need_2fa"] = need_2fa
        self.assertTrue(self.j("put", "/api/dl/settings", api_id="123", api_hash="abc", phone="+911",
                               chat_target="@cctvbot")["ok"])
        self.assertEqual(self.j("post", "/api/dl/login/send")["state"], "sent")
        return self.j("post", "/api/dl/login/verify", otp="12345")

    def scan(self, **f):
        return self.j("post", "/api/dl/scan", **f)

    def wait(self, want, t=15):
        end = time.time() + t
        while time.time() < end:
            p = self.j("get", "/api/dl/progress")["progress"]
            if p["status"] in want:
                return p
            time.sleep(0.05)
        self.fail("timeout, last: %s" % p)

    def test_01_page_and_masking(self):
        r = self.c.get("/downloads")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"downloads.js", r.data)
        self.assertEqual(self.c.get("/static/downloads.js").status_code, 200)
        s = self.j("get", "/api/dl/settings")
        self.assertNotIn("api_hash", s["settings"])

    def test_02_login_flow_and_wrong_code(self):
        self.assertEqual(self.j("put", "/api/dl/settings", api_id="12x")["ok"], False)
        self.j("put", "/api/dl/settings", api_id="123", api_hash="abc", phone="+911", chat_target="@cctvbot")
        self.j("post", "/api/dl/login/send")
        bad = self.j("post", "/api/dl/login/verify", otp="00000")
        self.assertFalse(bad["ok"])
        self.assertIn("Wrong login code", bad["error"])
        self.assertEqual(self.j("post", "/api/dl/login/verify", otp="12345")["state"], "done")
        st = self.j("get", "/api/dl/status")
        self.assertTrue(st["logged_in"] and st["connected"])
        self.j("post", "/api/dl/logout")
        self.assertFalse(self.j("get", "/api/dl/status")["logged_in"])

    def test_03_two_step_password(self):
        self.assertEqual(self.login(need_2fa=True)["state"], "need_password")
        self.assertFalse(self.j("post", "/api/dl/login/verify", password="nope")["ok"])
        self.assertEqual(self.j("post", "/api/dl/login/verify", password="pw")["state"], "done")
        self.j("post", "/api/dl/logout")

    def test_04_scan_filters_and_groups(self):
        self.login()
        r = self.scan()
        self.assertEqual(r["total"], 5)                       # holiday.mp4 is skipped
        self.assertEqual([g["date"] for g in r["groups"]], ["22-11-2026", "10-11-2026"])
        g = r["groups"][0]
        self.assertEqual([f["label"] for f in g["am"]], ["02:18 AM", "07:00 AM"])   # caption-only file found
        self.assertEqual([f["label"] for f in g["pm"]], ["02:18 PM", "05:00 PM · Part 1/2"])
        r = self.scan(start_date="2026-11-22", am_hours=[2])
        self.assertEqual(r["total"], 1)
        r = self.scan(start_date="2026-11-01", end_date="2026-11-15", pm_hours=[], am_hours=[])
        self.assertEqual(r["total"], 1)
        self.assertFalse(self.scan(start_date="2026-12-01", end_date="2026-11-01")["ok"])
        self.assertFalse(self.scan(am_hours=[13])["ok"])
        self.assertFalse(self.scan(download_path="/etc")["ok"])

    def test_05_scan_bad_chat_and_logged_out(self):
        self.j("put", "/api/dl/settings", api_id="123", api_hash="abc", phone="+911", chat_target="@nobody")
        self.j("post", "/api/dl/login/send")
        self.j("post", "/api/dl/login/verify", otp="12345")
        self.assertIn("Could not find that chat", self.scan()["error"])
        self.j("post", "/api/dl/logout")
        self.j("put", "/api/dl/settings", api_id="123", api_hash="abc", chat_target="@cctvbot")
        self.assertIn("Not signed in", self.scan()["error"])

    def test_06_thumb(self):
        self.login()
        self.scan()
        self.assertEqual(self.c.get("/api/dl/thumb/1").status_code, 200)
        self.assertEqual(self.c.get("/api/dl/thumb/999").status_code, 404)

    def test_07_download_with_retry_skip_and_failure(self):
        self.login()
        self.scan()
        dest = config.USB_ROOT + "/CCTV-SYSTEM/Telegram downloads"
        telethon.STATE["fail_ids"] = {2: 1, 3: 99}            # #2 works on retry, #3 never works
        r = self.j("post", "/api/dl/download", ids=["1", "2", "3"], download_path=dest)
        self.assertTrue(r["ok"], r)
        p = self.wait(("done", "error"))
        self.assertEqual(p["status"], "done", p)
        self.assertEqual(p["downloaded_files"], 2)
        self.assertEqual(p["failed_files_count"], 1)
        self.assertEqual(p["failed_list_names"], ["cam_1_2026-11-22_05-00-00-PM_to_05-15-00-PM_part1of2.mp4"])
        self.assertEqual(sorted(os.listdir(dest)), ["cam_1_2026-11-22_02-18-45-AM_to_02-21-00-AM.mkv",
                                                    "cam_1_2026-11-22_02-18-45-PM_to_02-21-00-PM.mp4"])
        self.assertEqual(os.path.getsize(dest + "/cam_1_2026-11-22_02-18-45-AM_to_02-21-00-AM.mkv"), 4000)
        self.j("post", "/api/dl/reset")
        # second run: existing same-size files are skipped, the caption-only file gets a readable name
        self.scan()
        self.j("post", "/api/dl/download", ids=["1", "4"], download_path=dest)
        p = self.wait(("done", "error"))
        self.assertEqual((p["skipped_files"], p["downloaded_files"]), (1, 1), p)
        self.assertIn("CCTV_2026-11-22_07-00-00-AM_4.mp4", os.listdir(dest))
        self.assertFalse([n for n in os.listdir(dest) if n.endswith(".part")])
        self.j("post", "/api/dl/reset")

    def test_08_download_guards_and_cancel(self):
        self.j("post", "/api/dl/logout")                       # forgets the scan of the earlier test
        self.login()
        self.assertIn("out of date", self.j("post", "/api/dl/download", ids=["1"])["error"])   # before any scan
        self.scan()
        self.assertFalse(self.j("post", "/api/dl/download", ids=["1"], download_path="/tmp/x")["ok"])
        self.assertFalse(self.j("post", "/api/dl/download", ids=[])["ok"])
        telethon.STATE["slow"] = 0.3
        self.assertTrue(self.j("post", "/api/dl/download", ids=["1", "2"],
                               download_path=config.USB_ROOT + "/c")["ok"])
        self.assertEqual(self.j("post", "/api/dl/download", ids=["2"])["ok"], False)             # already running
        self.j("post", "/api/dl/cancel")
        p = self.wait(("idle",))
        self.assertIn("cancelled", p["message"])
        left = os.listdir(config.USB_ROOT + "/c")
        self.assertFalse([n for n in left if n.endswith(".part")], left)


if __name__ == "__main__":
    unittest.main()
