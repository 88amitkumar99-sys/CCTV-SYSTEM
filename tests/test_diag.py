import importlib
import os


def test_ffmpeg_messages():
    from app import diag
    assert diag.ffmpeg_message("Connection refused")[1].startswith("🔌")
    assert diag.ffmpeg_message("Connection timed out")[1].startswith("⏱️")
    assert diag.ffmpeg_message("Network is unreachable")[1].startswith("🌐")
    assert diag.ffmpeg_message("Invalid data found when processing input")[0] == "warn"
    assert diag.ffmpeg_message("Something odd")[1] == "Something odd"


def test_ping_and_host():
    from app import diag
    assert diag.host_of("rtsp://u:p@192.168.1.5:554/x") == "192.168.1.5"
    assert diag.ping_status("").startswith("❔")


def test_journal(tmp_path, monkeypatch):
    from app import diag
    monkeypatch.setattr(diag, "JOURNAL_PATH", str(tmp_path / "j.log"))
    assert diag.journal_summary() is None
    diag.j_write("START", 1, "sigterm"); diag.j_write("SAVING", "a.mp4")
    done, lines = diag.journal_summary()
    assert not done and any("did NOT finish" in l for l in lines)
    diag.j_write("SAVED", "a.mp4"); diag.j_write("DONE", 2)
    done, lines = diag.journal_summary()
    assert done
