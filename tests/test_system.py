"""RAM size, reboot request and 'Record first to USB':  python3 -m unittest tests.test_system -v"""
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="cctv-sys-")
os.environ.update(DATA_DIR=TMP + "/data", RAM_DIR=TMP + "/ram", USB_ROOT=TMP + "/usb", CCTV_USB_ASSUME_PRESENT="1")
os.makedirs(TMP + "/usb", exist_ok=True)
sys.path.insert(0, ROOT)

from app import config, ctx, db, pipeline, usbmgr  # noqa: E402
from app.auth import Auth  # noqa: E402

usbmgr.ASSUME_PRESENT = True


class System(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(config.DATA_DIR, exist_ok=True)
        config.ensure_ram_dirs()
        db.init()
        ctx.cfg = config.ConfigStore()
        ctx.auth = Auth()
        ctx.usb = usbmgr.Usb()
        ctx.recorders = type("R", (), {"sync_async": lambda s: None, "status": lambda s, i, e=True: {"state": "off", "since": None}})()
        ctx.uploader = type("U", (), {"wake": type("E", (), {"set": lambda s: None})()})()
        ctx.preparer = type("P", (), {"wake": type("E", (), {"set": lambda s: None})()})()
        from app.web import create_app
        cls.c = create_app().test_client()

    def test_ram_size_saved_and_validated(self):
        r = self.c.put("/api/system/ram", json={"mb": 2048}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["system"]["configured_mb"], 2048)
        self.assertEqual(open(config.RAM_SIZE_PATH).read(), "2048")
        self.assertEqual(self.c.get("/api/config").get_json()["system"]["configured_mb"], 2048)
        for bad in (10, 99999, "x", None):
            self.assertFalse(self.c.put("/api/system/ram", json={"mb": bad}).get_json()["ok"])
        self.assertEqual(self.c.put("/api/system/ram", json={"mb": 4096}).get_json()["system"]["max"], 4096)

    def test_restart_needs_helper(self):
        hb = os.path.join(config.DATA_DIR, "watcher2_alive")
        if os.path.exists(hb):
            os.remove(hb)
        self.assertFalse(self.c.post("/api/system/restart").get_json()["ok"])
        self.assertFalse(os.path.exists(config.RESTART_REQ_PATH))
        open(hb, "w").close()
        self.assertTrue(self.c.post("/api/system/restart").get_json()["ok"])
        self.assertTrue(os.path.exists(config.RESTART_REQ_PATH))

    def test_record_to_saved_and_dirs(self):
        base = {"duration_mode": "15", "split_mode": "default", "save_mode": "cloud", "cloud_provider": "telegram"}
        self.assertFalse(self.c.put("/api/recording", json={**base, "record_to": "disk"}).get_json()["ok"])
        self.assertTrue(self.c.put("/api/recording", json={**base, "record_to": "usb"}).get_json()["ok"])
        self.assertEqual(ctx.cfg.get()["recording"]["record_to"], "usb")
        live = pipeline.live_dir()
        self.assertTrue(live.startswith(config.USB_ROOT) and live.endswith("LIVE"))
        pend = pipeline.pending_dir_for(os.path.join(live, "x.mkv"))
        self.assertTrue(pend.startswith(config.USB_ROOT) and pend.endswith("PENDING"))
        self.assertEqual(pipeline.pending_dir_for(os.path.join(config.LIVE_DIR, "x.mkv")), config.PENDING_DIR)
        self.assertTrue(self.c.put("/api/recording", json={**base, "record_to": "ram"}).get_json()["ok"])
        self.assertEqual(pipeline.live_dir(), config.LIVE_DIR)

    def test_pending_lists_both_disks(self):
        self.c.put("/api/recording", json={"record_to": "usb", "duration_mode": "15", "split_mode": "default",
                                           "save_mode": "cloud", "cloud_provider": "telegram"})
        for d in (config.PENDING_DIR, os.path.join(config.USB_ROOT, config.USB_APP_DIRNAME, config.USB_BUFFER_DIRNAME, "PENDING")):
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, f"f{int(time.time())}{len(d)}.mkv")
            open(p, "wb").write(b"x" * 10)
            pipeline.write_meta(p, {"id": p, "camera": "c", "start_ts": 1, "end_ts": 2, "part": 1, "parts": 1, "name": os.path.basename(p)})
        self.assertEqual(len(pipeline.list_pending()), 2)


if __name__ == "__main__":
    unittest.main()


class ScheduleAndLarge(unittest.TestCase):
    def test_in_schedule(self):
        import datetime as dt
        sc = {"enabled": True, "days": [0, 1, 2, 3, 4], "start": "08:00", "end": "20:00"}
        mon = dt.datetime(2026, 12, 21, 9, 0)            # Monday
        self.assertTrue(config.in_schedule(sc, mon))
        self.assertFalse(config.in_schedule(sc, mon.replace(hour=21)))
        self.assertFalse(config.in_schedule(sc, dt.datetime(2026, 12, 26, 9, 0)))     # Saturday
        night = {"enabled": True, "days": [0], "start": "22:00", "end": "06:00"}
        self.assertTrue(config.in_schedule(night, mon.replace(hour=23)))
        self.assertTrue(config.in_schedule(night, dt.datetime(2026, 12, 22, 5, 0)))      # Tuesday 05:00, started Monday
        self.assertFalse(config.in_schedule(night, dt.datetime(2026, 12, 22, 23, 0)))
        self.assertTrue(config.in_schedule({}, mon))
        self.assertTrue(config.in_schedule({"enabled": False, "days": []}, mon))
        with self.assertRaises(ValueError):
            config.clean_schedule({"start": "25:00"})

    def test_schedule_is_global_in_recording_config(self):
        if not hasattr(System, "c"):
            System.setUpClass()
        c = System.c
        base = {"duration_mode": "15", "split_mode": "default", "save_mode": "cloud", "cloud_provider": "telegram"}
        r = c.put("/api/recording", json={**base, "schedule": {"enabled": True, "days": [0, 1], "start": "01:00", "end": "01:30"}}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(ctx.cfg.get()["recording"]["schedule"]["days"], [0, 1])
        bad = c.put("/api/recording", json={**base, "schedule": {"enabled": True, "start": "99:99"}}).get_json()
        self.assertFalse(bad["ok"])
        cfg = ctx.cfg.get()
        self.assertEqual(config.cam_schedule({"schedule": {"enabled": False}}, cfg)["days"], [0, 1])
        c.put("/api/recording", json={**base, "schedule": {"enabled": False}})

    def test_update_install_and_pages(self):
        import io, json, tempfile, zipfile
        from app import updater
        if not hasattr(System, "c"):
            System.setUpClass()
        tmp = tempfile.mkdtemp()
        updater.CODE_DIR = os.path.join(tmp, "code"); updater.WORK_DIR = os.path.join(tmp, "u")
        updater.VERSION_PATH = os.path.join(updater.CODE_DIR, "version.json"); updater.IMAGE_REQS = os.path.join(tmp, "none")
        zp = os.path.join(tmp, "z.zip")
        with zipfile.ZipFile(zp, "w") as z:
            for n in ("app/__init__.py", "app/main.py", "app/web.py"):
                z.writestr("CCTV-SYSTEM-main/" + n, "X = 1\n")
            z.writestr("CCTV-SYSTEM-main/README.md", "x")
        info = {"sha": "abcdef1234", "date": "", "message": "test"}
        updater.install_zip(zp, info)
        self.assertEqual(updater.installed()["sha"], "abcdef1234")
        self.assertTrue(os.path.exists(os.path.join(updater.CODE_DIR, "app", "main.py")))
        self.assertFalse(os.path.exists(os.path.join(updater.CODE_DIR, "README.md")))
        bad = os.path.join(tmp, "b.zip")
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("x/other.txt", "x")
        with self.assertRaises(RuntimeError):
            updater.install_zip(bad, info)
        broken = os.path.join(tmp, "c.zip")
        with zipfile.ZipFile(broken, "w") as z:
            for n in ("app/__init__.py", "app/main.py", "app/web.py"):
                z.writestr("r/" + n, "def (:\n")
        with self.assertRaises(Exception):
            updater.install_zip(broken, info)
        self.assertEqual(updater.installed()["sha"], "abcdef1234")        # a broken download does not replace the good one
        c = System.c
        self.assertEqual(c.get("/update").status_code, 200)
        st = c.get("/api/update/status").get_json()
        self.assertTrue(st["ok"]); self.assertEqual(st["installed"]["sha"], "abcdef1234")

    def test_usb_cleanup_setting_and_cleaner(self):
        if not hasattr(System, "c"):
            System.setUpClass()
        c = System.c
        base = {"duration_mode": "15", "split_mode": "default", "save_mode": "usb", "cloud_provider": "telegram"}
        self.assertTrue(c.put("/api/recording", json={**base, "usb_cleanup": {"enabled": True, "days": 7, "max_percent": 80}}).get_json()["ok"])
        self.assertEqual(ctx.cfg.get()["recording"]["usb_cleanup"], {"enabled": True, "days": 7, "max_percent": 80})
        for bad in ({"days": 0}, {"days": 5, "max_percent": 10}, {"days": "x"}):
            self.assertFalse(c.put("/api/recording", json={**base, "usb_cleanup": bad}).get_json()["ok"])
        from app import cleaner
        root = tempfile.mkdtemp(prefix="rec-")
        os.makedirs(root + "/CAM_1")
        old, new = root + "/CAM_1/old.mkv", root + "/CAM_1/new.mkv"
        for p in (old, new):
            open(p, "wb").write(b"x" * 10)
        t = time.time()
        os.utime(old, (t - 10 * 86400, t - 10 * 86400))
        self.assertEqual(cleaner.clean(root, 7, 0), 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))
        os.utime(new, (t - 9 * 86400, t - 9 * 86400))
        self.assertEqual(cleaner.clean(root, 7, 0), 1)
        self.assertFalse(os.path.exists(root + "/CAM_1"))                 # empty camera folder removed

    def test_live_view_endpoint(self):
        if not hasattr(System, "c"):
            System.setUpClass()
        c = System.c
        self.assertFalse(c.post("/api/live/nope").get_json()["ok"])
        r = c.post("/api/cameras", json={"name": "L1", "source": "rtsp", "rtsp_url": "rtsp://1.2.3.4/s"}).get_json()
        d = c.post("/api/live/" + r["camera"]["id"]).get_json()
        self.assertTrue(d["ok"] and d["token"])

    def test_split_size_big_files(self):
        cfg = {"recording": {"split_mode": "default", "split_custom_mb": 0, "save_mode": "cloud",
                             "cloud_provider": "telegram", "telegram_large": True}}
        self.assertEqual(config.split_bytes(cfg), 1900 * 1024 * 1024)
        cfg["recording"]["telegram_large"] = False
        self.assertEqual(config.split_bytes(cfg), 46 * 1024 * 1024)
        cfg["recording"].update(telegram_large=True, cloud_provider="gdrive")
        self.assertEqual(config.split_bytes(cfg), 46 * 1024 * 1024)
