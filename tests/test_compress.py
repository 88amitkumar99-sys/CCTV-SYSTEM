import os
import subprocess

import pytest


def _mk(path):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15",
                    "-t", "3", "-c:v", "libx264", path], check=True)


@pytest.mark.parametrize("level", ["light", "strong"])
def test_compress_makes_playable_mp4(tmp_path, level):
    from app import media
    src = str(tmp_path / "a.mkv")
    _mk(src)
    parts = media.make_mp4_parts(src, str(tmp_path / "out"), "a", 40 * 1024 * 1024, compress=level)
    assert len(parts) == 1 and os.path.getsize(parts[0]) > 0
    assert media.probe_file(parts[0])["vcodec"] == ("hevc" if level == "strong" else "h264")


def test_stale_recording_rows(tmp_path, monkeypatch):
    from app import config, db
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path), raising=False)
    db._conn = None
    try:
        db.init()
    except TypeError:
        pass
    db.file_upsert("x1", camera="c", name="(recording...)", status="recording")
    assert db.close_stale_recordings(set(), older_than=-1) == 1
    assert [f for f in db.get_files(10) if f["id"] == "x1"][0]["status"] == "stopped"


def test_split_mkv_keeps_mkv(tmp_path):
    from app import media
    src = str(tmp_path / "big.mkv")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=25", "-t", "20",
                    "-c:v", "libx264", "-g", "25", "-b:v", "800k", src], check=True)
    limit = os.path.getsize(src) // 2 + 20000
    parts = media.split_mkv(src, str(tmp_path / "o"), "big", limit)
    assert len(parts) >= 2 and all(p.endswith(".mkv") and "_part " in p for p in parts)
    assert all(0 < os.path.getsize(p) <= limit for p in parts)
    assert media.split_mkv(src, str(tmp_path / "o2"), "big", os.path.getsize(src) * 2) == [src]
