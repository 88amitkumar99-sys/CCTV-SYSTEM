"""Download Recording page: pure helpers (names, filters, grouping, folder check)."""
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATA_DIR", "/tmp/cctv-unit-data")
os.environ.setdefault("RAM_DIR", "/tmp/cctv-unit-ram")

from app import config, downloader as dl  # noqa: E402

D = datetime.date


class Parse(unittest.TestCase):
    def test_new_name(self):
        i = dl.parse_recording("cam_1_2026-11-22_02-18-45-AM_to_02-21-00-AM.mkv")
        self.assertEqual((i["date"], i["hour"], i["minute"], i["ampm"], i["part"]), (D(2026, 11, 22), 2, 18, "AM", 0))

    def test_end_time_and_range(self):
        i = dl.parse_recording("Cam_1_2026-11-23_11-24-PM_to_11-25-PM_part2of3.mp4")
        self.assertEqual(i["end"], "11:25 PM")
        i = dl.parse_recording("", "USB-ALERT\nCAM1 8:47 PM to 8:53 PM\n14:11:26")
        self.assertEqual(i["end"], "08:53 PM")
        n = "Cam_1_2026-11-23_11-24-PM_to_11-25-PM_part2of3.mp4"
        g = dl.group_files([{"id": "1", "name": n, "bytes": 5, "info": dl.parse_recording(n)}])
        f = g[0]["pm"][0]
        self.assertEqual((f["day"], f["range"]), ("2026-11-23", "11:24 PM to 11:25 PM \u00b7 Part 2/3"))

    def test_new_name_without_seconds(self):
        i = dl.parse_recording("Cam_1_2026-11-23_11-24-PM_to_11-25-PM.mp4")
        self.assertEqual((i["date"], i["hour"], i["minute"], i["ampm"]), (D(2026, 11, 23), 11, 24, "PM"))

    def test_new_name_part(self):
        i = dl.parse_recording("CAM1_2026-11-22_11-45-00-PM_to_12-00-00-AM_part2of3.mp4")
        self.assertEqual((i["ampm"], i["hour"], i["part"], i["parts"]), ("PM", 11, 2, 3))

    def test_old_cambot_name(self):
        i = dl.parse_recording("CAMBOT-1_18-07-2026_09-45-30-PM_to_10-15-00-PM_part 1_2.mp4")
        self.assertEqual((i["date"], i["hour"], i["ampm"], i["part"], i["parts"]), (D(2026, 7, 18), 9, "PM", 1, 2))

    def test_caption_only(self):
        i = dl.parse_recording("", "CAM1 2:00 AM to 2:15 AM\n05:08:26 Part 1/3")
        self.assertEqual((i["date"], i["hour"], i["minute"], i["ampm"], i["part"], i["parts"]),
                         (D(2026, 8, 5), 2, 0, "AM", 1, 3))

    def test_usb_alert_caption(self):
        i = dl.parse_recording("", "USB-ALERT\nCAM1 2:00 PM to 2:15 PM\n14:11:26")
        self.assertEqual((i["date"], i["ampm"]), (D(2026, 11, 14), "PM"))

    def test_not_a_recording(self):
        self.assertIsNone(dl.parse_recording("holiday.mp4", "hello"))
        self.assertIsNone(dl.parse_recording("", ""))
        self.assertIsNone(dl.parse_recording("x_2026-13-40_02-00-00-AM.mkv"))


class Filters(unittest.TestCase):
    def info(self, h, ap, d=D(2026, 11, 22)):
        return {"date": d, "hour": h, "minute": 0, "ampm": ap, "part": 0, "parts": 0}

    def test_keys(self):
        self.assertEqual(dl.hour_keys([2, 12], [1]), {"02-AM", "12-AM", "01-PM"})
        with self.assertRaises(ValueError):
            dl.hour_keys([13], [])

    def test_matches(self):
        k = dl.hour_keys([2], [])
        self.assertTrue(dl.matches(self.info(2, "AM"), None, None, k))
        self.assertFalse(dl.matches(self.info(2, "PM"), None, None, k))     # AM and PM never mix
        self.assertTrue(dl.matches(self.info(5, "PM"), None, None, set()))  # nothing ticked = every hour
        self.assertFalse(dl.matches(self.info(2, "AM"), D(2026, 11, 23), None, k))
        self.assertFalse(dl.matches(self.info(2, "AM"), None, D(2026, 11, 21), k))
        self.assertTrue(dl.matches(self.info(2, "AM"), D(2026, 11, 22), D(2026, 11, 22), k))


class Group(unittest.TestCase):
    def test_group_sort(self):
        def e(i, name, size):
            return {"id": i, "name": name, "bytes": size, "info": dl.parse_recording(name)}
        g = dl.group_files([
            e(1, "cam_1_2026-11-21_03-00-00-PM_to_03-15-00-PM.mp4", 2048),
            e(2, "cam_1_2026-11-22_12-30-00-AM_to_12-45-00-AM.mp4", 1024),
            e(3, "cam_1_2026-11-22_02-00-00-AM_to_02-15-00-AM_part2of2.mp4", 1024 * 1024),
            e(4, "cam_1_2026-11-22_02-00-00-AM_to_02-15-00-AM_part1of2.mp4", 1024 * 1024),
        ])
        self.assertEqual([x["date"] for x in g], ["22-11-2026", "21-11-2026"])         # newest first
        self.assertEqual([f["id"] for f in g[0]["am"]], [2, 4, 3])                      # 12 AM first, parts in order
        self.assertEqual(g[0]["am"][1]["label"], "02:00 AM · Part 1/2")
        self.assertEqual(g[1]["pm"][0]["size_str"], "2.00 KB")
        self.assertEqual(g[0]["pm"], [])


class Folder(unittest.TestCase):
    def test_clean_dest(self):
        root = config.USB_ROOT.rstrip("/")
        self.assertEqual(dl.clean_dest(root + "/a//b/"), root + "/a/b")
        self.assertEqual(dl.clean_dest(""), dl.default_download_path())
        for bad in ("/etc", "/tmp/x", root + "/../etc", "relative/path", root + "x"):
            with self.assertRaises(dl.DownloaderError, msg=bad):
                dl.clean_dest(bad)

    def test_safe_filename(self):
        self.assertEqual(dl.safe_filename("../../etc/passwd", "f"), "passwd")
        self.assertEqual(dl.safe_filename("", "fallback.mp4"), "fallback.mp4")
        self.assertEqual(dl.safe_filename('a:b*c.mp4', "f"), "a_b_c.mp4")


if __name__ == "__main__":
    unittest.main()
