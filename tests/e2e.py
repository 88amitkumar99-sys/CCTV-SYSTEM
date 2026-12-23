"""End-to-end test with real ffmpeg and a fake Telegram server.

    python3 tests/e2e.py [--workdir /tmp/cctv-e2e]

What it proves (takes about 6-8 minutes because recordings are cut on real clock minutes):
  1. first start shows the Setup button, afterwards the three dashboard tiles
  2. recording is cut on clock boundaries, converted to streamable MP4 and split below the size limit
  3. Telegram receives thumbnail + caption (CAM / time / date / part x/y), streamable
  4. internet down -> files go to USB 'Pending for upload'; internet back -> uploaded with USB-ALERT
  5. SIGTERM -> live recording is saved to USB, next start uploads it and sends 'Graceful shutdown'
  6. kill -9 -> next start sends a crash alert
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from mock_telegram import MockTelegram  # noqa: E402

PORT = 18200
TG_PORT = 18081
BASE = f"http://127.0.0.1:{PORT}"
LIMIT_MB = 5
FAILS = []
PASSES = 0


def check(cond, msg):
    global PASSES
    if cond:
        PASSES += 1
        print(f"  PASS  {msg}")
    else:
        FAILS.append(msg)
        print(f"  FAIL  {msg}")
    return cond


def media_codec(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                        "-of", "csv=p=0", path], capture_output=True, text=True)
    return r.stdout.strip()


def wait_for(fn, timeout, what, every=2.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    print(f"  ...timed out waiting for: {what}")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="/tmp/cctv-e2e")
    a = ap.parse_args()
    wd = os.path.abspath(a.workdir)
    shutil.rmtree(wd, ignore_errors=True)
    data, ram, usb, out = (os.path.join(wd, d) for d in ("data", "ram", "usb", "tg"))
    for d in (data, ram, usb):
        os.makedirs(d)

    # ---- source video: H.264 + G.711 audio (G.711 is not valid in MP4 -> exercises the AAC fallback)
    src = os.path.join(wd, "source.mkv")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000", "-t", "20", "-c:v", "libx264",
                    "-preset", "ultrafast", "-b:v", "3M", "-maxrate", "3M", "-bufsize", "3M", "-g", "25",
                    "-c:a", "pcm_alaw", "-ac", "1", "-ar", "8000", src], check=True)

    tg = MockTelegram(TG_PORT, out)
    tg.start()

    env = dict(os.environ, PORT=str(PORT), DATA_DIR=data, RAM_DIR=ram, USB_ROOT=usb, TZ="Asia/Kolkata",
               CCTV_ALLOW_ANY_URL="1", CCTV_USB_ASSUME_PRESENT="1", CCTV_NET_PROBES=f"127.0.0.1:{TG_PORT}",
               TELEGRAM_API_BASE=f"http://127.0.0.1:{TG_PORT}", PYTHONUNBUFFERED="1")
    logf = open(os.path.join(wd, "app.log"), "ab")
    procs = []

    def start_app():
        p = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=ROOT, env=env, stdout=logf, stderr=logf)
        procs.append(p)
        ok = wait_for(lambda: requests.get(BASE + "/healthz", timeout=2).text == "ok", 40, "web panel", 0.5)
        check(ok, "web panel is up")
        return p

    s = requests.Session()
    try:
        # ------------------------------------------------------------------ 1. first start
        print("\n[1] First start / dashboard")
        app = start_app()
        home = s.get(BASE + "/").text
        check(">Setup<" in home and "/setup/start" in home, "first start shows the Setup button")
        r = s.post(BASE + "/setup/start", allow_redirects=False)
        check(r.status_code == 303 and r.headers.get("Location") in ("/setup", "/security?first=1"),
              "Setup button opens the camera setup page (first time: the password offer)")
        home = s.get(BASE + "/").text
        check(">Setup<" not in home and "Camera Setup" in home and "Live Logs" in home
              and "Download Recording" in home, "after setup the home page shows the 3 tiles")
        for page in ("/setup", "/logs", "/downloads", "/static/logo.svg", "/favicon.ico", "/static/app.js",
                     "/static/setup.js", "/static/logs.js", "/static/style.css"):
            check(s.get(BASE + page).status_code == 200, f"GET {page} works")

        # ------------------------------------------------------------------ 2. configuration via the API
        print("\n[2] Configuration")
        r = s.put(BASE + "/api/telegram", json={"bot_name": "Test bot", "bot_token": "123456:" + "A" * 30,
                                                 "chat_id": "42"}).json()
        check(r.get("ok") and r.get("verified"), "Telegram bot token verified (getMe)")
        r = s.put(BASE + "/api/recording", json={"duration_mode": "custom", "duration_custom_min": 1,
                                                  "split_mode": "custom", "split_custom_mb": LIMIT_MB,
                                                  "save_mode": "cloud", "cloud_provider": "telegram"}).json()
        check(r.get("ok"), "recording settings saved (1 minute files, 5 MB split)")
        r = s.post(BASE + "/api/cameras", json={"name": "CAM 1", "source": "rtsp", "rtsp_url": src}).json()
        check(r.get("ok"), "camera added")
        cam_id = r["camera"]["id"]
        r = s.post(BASE + "/api/cameras", json={"name": "bad", "source": "rtsp", "rtsp_url": ""}).json()
        check(not r.get("ok"), "empty RTSP URL is rejected")
        r = s.post(BASE + "/api/camera/test", json={"source": "rtsp", "rtsp_url": src}).json()
        check(r.get("ok") and r.get("token"), f"camera test works ({r.get('video')})")
        if r.get("token"):
            resp = requests.get(BASE + "/api/preview/" + r["token"], stream=True, timeout=15)
            chunk = next(resp.iter_content(4096))
            check(resp.status_code == 200 and b"--frame" in chunk, "live preview streams MJPEG frames")
            resp.close()

        # ------------------------------------------------------------------ 3. recording -> Telegram
        print("\n[3] Recording, MP4 conversion, split and Telegram upload (waits for clock minutes)")
        got = wait_for(lambda: any("Part 1/" in v["caption"] for v in tg.snapshot()[0]), 260,
                       "a recording that was split into parts", 3)
        videos, messages = tg.snapshot()
        check(len(videos) >= 2, f"Telegram received {len(videos)} video(s)")
        check(bool(got), "a full-minute recording was split into several parts")
        limit = LIMIT_MB * 1024 * 1024
        check(all(v["size"] <= limit for v in videos), "every part is within the 5 MB limit "
              f"(largest {max(v['size'] for v in videos) / 1048576:.2f} MB)" if videos else "no videos")
        check(all(v["streaming"] == "true" for v in videos), "all videos are sent as streamable")
        check(all(0 < v["thumb_size"] < 200 * 1024 for v in videos), "every video has a thumbnail (< 200 kB)")
        check(all(v["chat_id"] == "42" for v in videos), "sent to the configured chat")
        for v in videos[:6]:
            with open(v["path"], "rb") as f:
                head = f.read(12)
            check(head[4:8] == b"ftyp", f"{os.path.basename(v['path'])} is an MP4 file")
            pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                                 v["path"]], capture_output=True, text=True).stdout.split()
            check("h264" in pr and "aac" in pr, f"  streams: {','.join(pr)} (G.711 was converted to AAC)")
        multi = [v for v in videos if "Part " in v["caption"]]
        if multi:
            cap = multi[0]["caption"].splitlines()
            check(len(cap) == 2 and cap[0].startswith("CAM 1 ") and " to " in cap[0], f"caption line 1: {cap[0]!r}")
            check(len(cap) == 2 and cap[1].count(":") == 2 and "Part 1/" in cap[1], f"caption line 2: {cap[1]!r}")
        check(not any(v["caption"].startswith("USB-ALERT") for v in videos), "no USB-ALERT while upload works")
        files = s.get(BASE + "/api/files").json()["files"]
        check(any(f["status"] == "uploaded" for f in files), "file tracking shows uploaded files")
        check(any(f["name"].startswith("CAM_1_") and "_to_" in f["name"] for f in files), "file names follow the pattern")
        up = [f for f in files if f["status"] == "uploaded"]
        if up:
            msgs = [e["msg"] for f in files for e in f["events"]]
            check(any("Deleted from RAM" in m for m in msgs), "history says the file was deleted from RAM")
        ram_pending = os.path.join(ram, "CCTV-SYSTEM", "PENDING")
        emptied = wait_for(lambda: not [x for x in os.listdir(ram_pending) if not x.startswith(".")], 60,
                           "RAM PENDING folder empty", 3)
        check(bool(emptied), "RAM PENDING folder is empty after the uploads (files deleted from RAM)")
        logs = s.get(BASE + "/api/logs").json()["logs"]
        check(any("Uploaded" in l["msg"] for l in logs), "human readable log has upload lines")
        check(len(s.get(BASE + "/api/rawlogs").json()["logs"]) > 0, "raw log is available")
        ov = s.get(BASE + "/api/overview").json()
        check(ov["net"]["internet"] and ov["cameras"][0]["state"] == "recording", "overview: internet ok, camera recording")

        # ------------------------------------------------------------------ 4. internet down -> USB -> back
        print("\n[4] Internet down: files are parked on USB, uploaded again (USB-ALERT) when it is back")
        tg.stop()
        t_down = time.time()
        pending_dir = os.path.join(usb, "CCTV-SYSTEM", "Pending for upload")
        parked = wait_for(lambda: [f for f in os.listdir(pending_dir) if f.endswith((".mkv", ".mp4"))]
                          if os.path.isdir(pending_dir) else None, 150, "files in USB 'Pending for upload'", 3)
        check(bool(parked), f"files were saved to USB 'Pending for upload' ({len(parked or [])} file(s))")
        flag = json.load(open(os.path.join(data, "usb_pending.json"))) if os.path.exists(
            os.path.join(data, "usb_pending.json")) else {}
        check(bool(flag.get("files")), "the 'pending on USB' flag is stored on the SD card (data volume)")
        ram_dir = os.path.join(ram, "CCTV-SYSTEM", "PENDING")
        ram_left = wait_for(lambda: not [f for f in os.listdir(ram_dir) if f.endswith((".mkv", ".mp4"))], 60,
                            "RAM emptied after parking", 3)
        check(bool(ram_left), "parked files were removed from RAM")
        time.sleep(max(0, 70 - (time.time() - t_down)))             # outage must last > 60 s to trigger the alert
        before = len(tg.snapshot()[0])
        tg.start()
        back = wait_for(lambda: any(v["caption"].startswith("USB-ALERT") for v in tg.snapshot()[0][before:]), 120,
                        "USB-ALERT upload", 3)
        check(bool(back), "files from USB were uploaded with the USB-ALERT caption")
        left = wait_for(lambda: not [f for f in os.listdir(pending_dir) if f.endswith((".mkv", ".mp4"))], 90,
                        "USB pending folder empty", 3)
        check(bool(left), "files were deleted from USB after upload")
        check(bool(wait_for(lambda: any("No internet" in m for m in tg.snapshot()[1]), 60, "no-internet alert", 3)),
              "alert 'No internet' was delivered once the connection was back")
        ok_alert = wait_for(lambda: [m for m in tg.snapshot()[1] if "Internet is OK again" in m], 60,
                            "internet restored alert", 3)
        check(bool(ok_alert) and " to " in ok_alert[0], "alert says when the internet was down (from ... to ...)")

        # ------------------------------------------------------------------ 5. camera controls
        print("\n[5] Camera controls (toggle / edit / delete)")
        r = s.post(BASE + f"/api/cameras/{cam_id}/toggle", json={"enabled": False}).json()
        check(r.get("ok") and r["enabled"] is False, "toggle off")
        time.sleep(4)
        cams = s.get(BASE + "/api/cameras").json()["cameras"]
        check(cams[0]["status"]["state"] == "off", "camera state is Off")
        r = s.post(BASE + f"/api/cameras/{cam_id}/toggle", json={"enabled": True}).json()
        check(r.get("ok") and r["enabled"] is True, "toggle on")
        r = s.put(BASE + f"/api/cameras/{cam_id}", json={"name": "CAM 1", "source": "rtsp", "rtsp_url": src}).json()
        check(r.get("ok"), "edit camera")

        # ------------------------------------------------------------------ 6. graceful shutdown
        print("\n[6] Graceful shutdown (SIGTERM): live recording saved to USB, uploaded after the next start")
        wait_for(lambda: s.get(BASE + "/api/cameras").json()["cameras"][0]["status"]["state"] == "recording", 40,
                 "camera recording again", 2)
        time.sleep(12)                                              # let the live file grow
        before_msgs = len(tg.snapshot()[1])
        before_vid = len(tg.snapshot()[0])
        t0 = time.time()
        app.send_signal(signal.SIGTERM)
        try:
            app.wait(timeout=90)
            check(True, f"process exited after SIGTERM in {time.time() - t0:.1f}s")
        except subprocess.TimeoutExpired:
            check(False, "process exited after SIGTERM")
            app.kill()
        st = json.load(open(os.path.join(data, "state.json")))
        check(st.get("clean_shutdown") is True, "state file says: clean shutdown")
        saved = [f for f in os.listdir(pending_dir) if not f.startswith(".") and (f.endswith(".mkv") or f.endswith(".mp4"))]
        check(bool(saved), f"the live recording was saved to USB ({saved[:1]})")
        time.sleep(3)
        app = start_app()
        gs = wait_for(lambda: any("Graceful shutdown" in m for m in tg.snapshot()[1][before_msgs:]), 40,
                      "graceful shutdown alert", 2)
        check(bool(gs), "alert 'Graceful shutdown ... off from X to Y' was sent")
        up2 = wait_for(lambda: any(v["caption"].startswith("USB-ALERT") for v in tg.snapshot()[0][before_vid:]), 120,
                       "USB file uploaded after restart", 3)
        check(bool(up2), "the saved recording was uploaded automatically after the container started")
        check(">Setup<" not in s.get(BASE + "/").text, "after a restart the Setup button is not shown")

        # ------------------------------------------------------------------ 7. crash
        print("\n[7] kill -9 -> crash / power-cut style alert on next start")
        before_msgs = len(tg.snapshot()[1])
        app.kill()
        app.wait()
        app = start_app()
        pc = wait_for(lambda: any(("Crash" in m or "Power cut" in m) for m in tg.snapshot()[1][before_msgs:]), 40,
                      "crash alert", 2)
        check(bool(pc), "alert sent after an unclean stop")

        # ------------------------------------------------------------------ 8. Save to USB: same split + encoding as Telegram
        print("\n[8] 'Save to USB' mode: MP4 parts (split size) with strong H.265 encoding, one folder per camera")
        r = s.put(BASE + "/api/recording", json={"duration_mode": "custom", "duration_custom_min": 1,
                                                  "split_mode": "custom", "split_custom_mb": LIMIT_MB,
                                                  "save_mode": "usb", "compress": True,
                                                  "compress_level": "strong"}).json()
        check(r.get("ok"), "USB mode + strong encoding saved")
        rec_dir = os.path.join(usb, "CCTV-SYSTEM", "recording", "CAM_1")
        got = wait_for(lambda: [f for f in os.listdir(rec_dir) if f.endswith(".mkv") and
                                os.path.getsize(os.path.join(rec_dir, f)) > 20000 and
                                media_codec(os.path.join(rec_dir, f)) == "hevc"]
                       if os.path.isdir(rec_dir) else None, 240, "MKV files in the USB camera folder", 4)
        got = [f for f in (got or []) if media_codec(os.path.join(rec_dir, f)) == "hevc"] or got
        check(bool(got), f"USB camera folder holds MKV files ({len(got or [])})")
        if got:
            limit = LIMIT_MB * 1024 * 1024
            sizes = [os.path.getsize(os.path.join(rec_dir, f)) for f in got]
            check(all(0 < z <= limit for z in sizes), f"every USB part is within the limit and not empty ({sizes[:3]})")
            pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                                 os.path.join(rec_dir, got[0])], capture_output=True, text=True).stdout.split()
            check("hevc" in pr, f"USB MKV was encoded live with H.265 (streams: {','.join(pr)})")
        check(not [f for f in os.listdir(rec_dir) if f.endswith(".mp4")], "USB holds MKV files only (no MP4)")
        files = s.get(BASE + "/api/files").json()["files"]
        msgs = [e["msg"] for f in files for e in f["events"]]
        check(any("re-encoded while recording" in m for m in msgs), "file history logs the live encoding")
        logs = s.get(BASE + "/api/logs").json()["logs"]
        check(not any("saved to USB (0 B)" in l["msg"] for l in logs[-60:]), "USB log lines show the real file size")
    finally:
        for p in procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    p.kill()
        tg.stop()

    print(f"\n{PASSES} checks passed, {len(FAILS)} failed")
    for f in FAILS:
        print("  FAILED:", f)
    print(f"logs: {os.path.join(wd, 'app.log')}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
