"""Fast unit tests (no ffmpeg, no network):  python3 -m unittest discover -s tests -v"""
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATA_DIR", "/tmp/cctv-unit-data")
os.environ.setdefault("RAM_DIR", "/tmp/cctv-unit-ram")

from app import config, onvif, pipeline, recorder, uploader, util  # noqa: E402


def ts(h, m, s=0, day=14):
    return datetime.datetime(2026, 11, day, h, m, s).timestamp()


class NamingAndCaption(unittest.TestCase):
    def test_file_name(self):
        # the name carries AM / PM, so a file from 02:18 AM can never be mixed up with one from 02:18 PM
        self.assertEqual(pipeline.make_base("CAM 1", ts(2, 0), ts(2, 15)), "CAM_1_14-11-2026_02-00-00-AM_to_02-15-00-AM")
        self.assertEqual(pipeline.make_base("cam_1", ts(14, 18, 45), ts(14, 21)),
                         "cam_1_14-11-2026_02-18-45-PM_to_02-21-00-PM")

    def test_file_name_noon_and_midnight(self):
        self.assertEqual(pipeline.make_base("CAM1", ts(11, 45), ts(12, 0)), "CAM1_14-11-2026_11-45-00-AM_to_12-00-00-PM")
        self.assertEqual(pipeline.make_base("CAM1", ts(0, 0), ts(0, 15)), "CAM1_14-11-2026_12-00-00-AM_to_12-15-00-AM")

    def test_file_name_crossing_midnight(self):
        self.assertEqual(pipeline.make_base("CAM1", ts(23, 50), ts(0, 5, day=15)),
                         "CAM1_14-11-2026_11-50-00-PM_to_12-05-00-AM")

    def test_caption_single(self):
        meta = {"camera": "CAM1", "start_ts": ts(2, 0), "end_ts": ts(2, 15), "part": 1, "parts": 1}
        self.assertEqual(uploader.build_caption(meta), "CAM1 2:00 AM to 2:15 AM\n14:11:26")

    def test_caption_parts_and_usb(self):
        meta = {"camera": "CAM1", "start_ts": ts(14, 0), "end_ts": ts(14, 15), "part": 2, "parts": 3,
                "from_usb": True}
        self.assertEqual(uploader.build_caption(meta), "USB-ALERT\nCAM1 2:00 PM to 2:15 PM\n14:11:26 Part 2/3")


class ClockAlignment(unittest.TestCase):
    def test_boundary_snap(self):
        # file opened 3 s after the 14:30 boundary (waited for a key-frame) -> labelled 14:30:00
        self.assertEqual(recorder.snap_to_boundary(int(ts(14, 30, 3)), 900, False), int(ts(14, 30)))
        # first file of a run keeps its real start time (e.g. started at 14:25:07)
        self.assertEqual(recorder.snap_to_boundary(int(ts(14, 25, 7)), 900, True), int(ts(14, 25, 7)))


class ConfigMath(unittest.TestCase):
    def test_duration_and_split(self):
        cfg = config.DEFAULT_CONFIG
        self.assertEqual(config.duration_seconds(cfg), 900)
        self.assertEqual(config.split_bytes(cfg), 46 * 1024 * 1024)
        c2 = {"recording": {**cfg["recording"], "duration_mode": "30", "split_mode": "custom", "split_custom_mb": 99}}
        self.assertEqual(config.duration_seconds(c2), 1800)
        self.assertEqual(config.split_bytes(c2), 49 * 1024 * 1024)          # clamped below Telegram's 50 MB

    def test_usb_default_path(self):
        self.assertEqual(config.usb_recordings_path(config.DEFAULT_CONFIG, "/mnt/usb"),
                         "/mnt/usb/CCTV-SYSTEM/recording")


class Helpers(unittest.TestCase):
    def test_mask(self):
        self.assertNotIn("secret", util.mask("rtsp://admin:secret@10.0.0.5/stream"))
        self.assertNotIn("AAAAAAAAAAAAAAAAAAAAAAAA", util.mask("https://api.telegram.org/bot123456:AAAAAAAAAAAAAAAAAAAAAAAA/x"))

    def test_onvif_credentials(self):
        self.assertEqual(onvif.with_credentials("rtsp://0.0.0.0:554/s1", "a b", "p@ss", host="10.0.0.5"),
                         "rtsp://a%20b:p%40ss@10.0.0.5:554/s1")

    def test_safe_name(self):
        self.assertEqual(util.safe_name("CAM 1 / front"), "CAM_1_front")


if __name__ == "__main__":
    unittest.main()
