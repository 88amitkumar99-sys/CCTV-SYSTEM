"""Download Recording: Google Drive tab and USB tab, down time history, new file names.
   python3 -m unittest tests.test_sources -v"""
import base64
import os
import sys
import tempfile
import time
import time as _t
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_downloader_api as base  # noqa: E402  (sets up the temp dirs and the fake telethon)

from app import config, ctx, db, dl_sources, downloader as dl, pipeline, recorder  # noqa: E402
from app.providers import gdrive  # noqa: E402


class FakeResp:
    def __init__(self, data=None, status=200, content=None):
        self._d, self.status_code, self._c = data or {}, status, content
        self.headers = {"Content-Length": str(len(content))} if content is not None else {}

    def json(self):
        return self._d

    def iter_content(self, n):
        c = self._c
        for i in range(0, len(c), n):
            yield c[i:i + n]


DRIVE = {"f1": b"x" * 3000, "f2": b"y" * 5000, "f3": b"z" * 700}
LISTING = {
    "root": [{"id": "cam", "name": "CAM 1", "mimeType": "application/vnd.google-apps.folder"}],
    "cam": [{"id": "f1", "name": "CAM_1_2026-11-23_02-18-AM_to_02-33-AM.mp4", "size": "3000", "mimeType": "video/mp4"},
            {"id": "f2", "name": "CAM_1_2026-11-23_02-18-PM_to_02-33-PM_part 1_2.mp4", "size": "5000", "mimeType": "video/mp4"},
            {"id": "f3", "name": "CAM_1_2026-11-10_01-00-AM_to_01-15-AM.mp4", "size": "700", "mimeType": "video/mp4"},
            {"id": "x", "name": "notes.txt", "size": "3", "mimeType": "text/plain"}],
}
FAIL = {"f3": 99}


def fake_req(method, url, gd, **kw):
    p = kw.get("params") or {}
    if url.endswith("/files") and "q" in p:
        q = p["q"]
        if "name='" in q:
            return FakeResp({"files": [{"id": "root"}]})
        parent = q.split("'")[1]
        return FakeResp({"files": LISTING.get(parent, [])})
    if url.endswith("/files"):
        return FakeResp({"files": []})
    fid = url.rsplit("/", 1)[1]
    if FAIL.get(fid):
        FAIL[fid] -= 1
        return FakeResp({"error": {"message": "boom"}}, 500)
    return FakeResp(content=DRIVE[fid])


class Sources(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = base.build()
        cls._orig = gdrive._req
        gdrive._req = fake_req
        ctx.cfg.update(lambda c: c["gdrive"].update(client_id="id", refresh_token="tok", folder_name="CCTV-SYSTEM"))
        dl.RETRY_WAITS = (0.1, 0.1)

    @classmethod
    def tearDownClass(cls):
        gdrive._req = cls._orig

    def j(self, method, url, **body):
        r = self.c.get(url) if method == "get" else getattr(self.c, method)(url, json=body)
        return r.get_json()

    def wait(self):
        end = time.time() + 15
        while time.time() < end:
            p = self.j("get", "/api/dl/progress")["progress"]
            if p["status"] in ("done", "error", "idle"):
                return p
            time.sleep(0.05)
        self.fail("timeout")

    # ------------------------------------------------------------------ Google Drive
    def test_01_drive_status_scan(self):
        st = self.j("get", "/api/gd/status")
        self.assertTrue(st["configured"] and st["working"], st)
        r = self.j("post", "/api/gd/scan")
        self.assertEqual(r["total"], 3)                                  # notes.txt is not a recording
        self.assertEqual([g["date"] for g in r["groups"]], ["23-11-2026", "10-11-2026"])
        self.assertEqual(self.j("post", "/api/gd/scan", am_hours=[2])["total"], 1)

    def test_02_drive_not_configured(self):
        ctx.cfg.update(lambda c: c["gdrive"].update(refresh_token=""))
        try:
            st = self.j("get", "/api/gd/status")
            self.assertFalse(st["configured"])
            self.assertIn("not configured", self.j("post", "/api/gd/scan")["error"])
        finally:
            ctx.cfg.update(lambda c: c["gdrive"].update(refresh_token="tok"))

    def test_03_drive_download_retry_skip_fail(self):
        self.j("post", "/api/gd/scan")
        dest = config.USB_ROOT + "/CCTV-SYSTEM/Google Drive downloads"
        FAIL.update(f2=1, f3=99)
        self.assertTrue(self.j("post", "/api/gd/download", ids=["f1", "f2", "f3"], download_path=dest)["ok"])
        p = self.wait()
        self.assertEqual((p["status"], p["downloaded_files"], p["failed_files_count"]), ("done", 2, 1), p)
        self.assertEqual(sorted(os.listdir(dest)), ["CAM_1_2026-11-23_02-18-AM_to_02-33-AM.mp4",
                                                    "CAM_1_2026-11-23_02-18-PM_to_02-33-PM_part 1_2.mp4"])
        self.assertEqual(os.path.getsize(dest + "/CAM_1_2026-11-23_02-18-AM_to_02-33-AM.mp4"), 3000)
        self.j("post", "/api/dl/reset")
        FAIL["f3"] = 0
        self.j("post", "/api/gd/download", ids=["f1", "f3"], download_path=dest)
        p = self.wait()
        self.assertEqual((p["skipped_files"], p["downloaded_files"]), (1, 1), p)
        self.j("post", "/api/dl/reset")
        self.assertFalse(self.j("post", "/api/gd/download", ids=["f1"], download_path="/tmp/x")["ok"])
        self.assertIn("out of date", self.j("post", "/api/gd/download", ids=["nope"])["error"])

    # ------------------------------------------------------------------ USB
    def make_usb(self):
        d = config.USB_ROOT + "/CCTV-SYSTEM/recording"
        os.makedirs(d, exist_ok=True)
        for name, n in (("CAM_1_2026-11-23_02-18-AM_to_02-33-AM.mp4", 2000), ("CAM_1_2026-11-22_05-00-PM_to_05-15-PM.mkv", 1000),
                        ("random_video.mp4", 500), (".hidden.mp4", 5), ("readme.txt", 5)):
            with open(os.path.join(d, name), "wb") as f:
                f.write(bytes(range(256)) * (n // 256) + b"e" * (n % 256))
            if name == "random_video.mp4":
                os.utime(os.path.join(d, name), (1700000000, 1700000000))     # 2023
        return d

    def test_10_usb_scan_play_download(self):
        self.make_usb()
        self.assertTrue(self.j("get", "/api/usb/status")["present"])
        r = self.j("post", "/api/usb/scan")
        names = [f["name"] for g in r["groups"] for f in g["am"] + g["pm"]]
        self.assertIn("random_video.mp4", names)                        # no date in the name: the file date is used
        self.assertNotIn(".hidden.mp4", names)
        self.assertNotIn("readme.txt", names)
        r2 = self.j("post", "/api/usb/scan", start_date="2026-11-23", end_date="2026-11-23", am_hours=[2])
        self.assertGreaterEqual(r2["total"], 1)                          # (a Drive download of the same day may be on the drive too)
        self.assertTrue(all(f["name"].startswith("CAM_1_2026-11-23_02-18-AM") for g in r2["groups"] for f in g["am"]))
        self.assertEqual(r2["groups"][0]["pm"], [])
        fid = [f["id"] for g in r["groups"] for f in g["am"] if f["name"].startswith("CAM_1_2026-11-23") and f["bytes"] == 2000][0]
        resp = self.c.get("/api/usb/file/" + fid, headers={"Range": "bytes=10-19"})
        self.assertEqual((resp.status_code, len(resp.data)), (206, 10))
        self.assertEqual(resp.mimetype, "video/mp4")
        resp = self.c.get("/api/usb/file/" + fid + "?dl=1")
        self.assertEqual(len(resp.data), 2000)
        self.assertIn("attachment", resp.headers["Content-Disposition"])

    def test_13_thumbnails(self):
        import subprocess
        d = os.path.join(config.USB_ROOT, "CCTV-SYSTEM", "thumbtest")
        os.makedirs(d, exist_ok=True)
        real = os.path.join(d, "REAL_2026-11-24_03-00-AM_to_03-01-AM.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=5", "-t", "3",
                        "-pix_fmt", "yuv420p", "-y", real], check=True)
        r = self.j("post", "/api/usb/scan", start_date="2026-11-24", end_date="2026-11-24")
        f = [x for g in r["groups"] for x in g["am"] if x["name"].startswith("REAL_")][0]
        self.assertEqual((f["day"], f["range"]), ("2026-11-24", "03:00 AM to 03:01 AM"))
        resp = self.c.get("/api/usb/thumb/" + f["id"])
        self.assertEqual((resp.status_code, resp.mimetype), (200, "image/jpeg"))
        self.assertEqual(self.c.get("/api/usb/thumb/!!!").status_code, 404)
        self.assertTrue(self.j("get", "/api/gd/status")["gdrive"]["connected"])
        self.assertEqual(self.c.get("/api/gd/thumb/nothing").status_code, 404)

    def test_11_usb_path_traversal(self):
        enc = lambda s: base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")  # noqa: E731
        for bad in ("../../etc/passwd", "/etc/passwd", "CCTV-SYSTEM/recording/readme.txt", "nothing.mp4"):
            self.assertEqual(self.c.get("/api/usb/file/" + enc(bad)).status_code, 404, bad)
        self.assertEqual(self.c.get("/api/usb/file/!!!").status_code, 404)

    def test_12_pages_ok(self):
        r = self.c.get("/downloads")
        self.assertIn(b'data-src="gdrive"', r.data)
        self.assertIn(b"Download Recording", r.data)
        self.assertIn(b'class="top-title"', r.data)

    # ------------------------------------------------------------------ down time history
    def test_20_downtime(self):
        a = db.downtime_add("internet", 1000.0)
        db.downtime_close(a, 1090.0)
        db.downtime_add("power", 2000.0, 2600.0)
        db.downtime_add("graceful", 3000.0, 3100.0)
        open_id = db.downtime_add("internet", 5000.0)
        d = self.j("get", "/api/downtime")
        self.assertEqual([r["end"] for r in d["internet"]], [None, 1090.0])
        self.assertEqual(d["power"][0]["start"], 2000.0)
        self.assertEqual(len(d["graceful"]), 1)
        db.downtime_close_open("internet", 5500.0)
        self.assertEqual(self.j("get", "/api/downtime")["internet"][0]["end"], 5500.0)
        self.assertTrue(open_id)

    # ------------------------------------------------------------------ names
    def test_30_live_names(self):
        self.assertEqual(recorder.live_name_pattern("CAM 1"), "CAM_1_%d-%m-%Y_%I-%M-%S-%p.mkv")
        self.assertEqual(_t.strftime("Cam_1_%d-%m-%Y_%I-%M-%S-%p.mkv", _t.strptime("2026-11-23 23:24:05", "%Y-%m-%d %H:%M:%S")),
                         "Cam_1_23-11-2026_11-24-05-PM.mkv")
        d = tempfile.mkdtemp()
        p = os.path.join(d, "Cam_1_23-11-2026_11-24-05-PM.ts")
        open(p, "w").close()
        self.assertEqual(recorder._parse_open_ts(p), int(_t.mktime(_t.strptime("2026-11-23 23:24:05", "%Y-%m-%d %H:%M:%S"))))
        am = os.path.join(d, "Cam_1_23-11-2026_12-05-30-AM.ts")
        open(am, "w").close()
        self.assertEqual(recorder._parse_open_ts(am), int(_t.mktime(_t.strptime("2026-11-23 00:05:30", "%Y-%m-%d %H:%M:%S"))))

    def _make_ts(self, path):
        import subprocess
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=5", "-t", "2",
                        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-f", "mpegts", "-y", path], check=True)

    def test_31_finalize_name_and_no_overwrite(self):
        os.makedirs(config.LIVE_DIR, exist_ok=True)
        cam = {"id": "abc", "name": "Cam 1"}
        s = int(_t.mktime(_t.strptime("2026-11-23 23:24:55", "%Y-%m-%d %H:%M:%S")))
        for i in range(2):
            live = os.path.join(config.LIVE_DIR, "Cam_1_23-11-2026_11-24-55-PM.ts")
            self._make_ts(live)
            pipeline.finalize_segment(cam, live, f"abc_{i}", s, s + 66)
            self.assertFalse(os.path.exists(live))                   # the .ts is gone, a .mkv took its place
        files = sorted(os.listdir(config.PENDING_DIR))
        self.assertIn("Cam_1_23-11-2026_11-24-55-PM_to_11-26-01-PM.mkv", files)
        self.assertIn("Cam_1_23-11-2026_11-24-55-PM_to_11-26-01-PM_2.mkv", files)
        from app import media
        self.assertTrue(media.probe_file(os.path.join(config.PENDING_DIR, files[0]))["vcodec"])

    def test_32_broken_ts_is_deleted(self):
        os.makedirs(config.LIVE_DIR, exist_ok=True)
        live = os.path.join(config.LIVE_DIR, "Cam_9_23-11-2026_11-30-00-PM.ts")
        with open(live, "wb") as f:
            f.write(b"not a video" * 50)
        before = set(os.listdir(config.PENDING_DIR))
        pipeline.finalize_segment({"id": "zz", "name": "Cam 9"}, live, "zz_1", 1000, 1100)
        self.assertFalse(os.path.exists(live))
        self.assertEqual(set(os.listdir(config.PENDING_DIR)), before)


if __name__ == "__main__":
    unittest.main()
