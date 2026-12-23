# CCTV-SYSTEM

A single Docker container that turns a Raspberry Pi (or any small Linux / OpenWrt box with Docker) into a
camera recorder. It records RTSP / ONVIF cameras into a **RAM disk** (or straight to a USB drive) as
clock-aligned video files, and then saves them to **Telegram**, **Google Drive** or a **USB drive**.
The SD card is never used for video, so it does not wear out.

Everything is configured in a web panel, in English: `http://<device-ip>:200`

## Features

**Recording**
* RTSP cameras (URL + live test) and ONVIF cameras (network search or manual IP). Per-camera RTSP | ONVIF slide toggle.
* Any number of cameras, each with its own On/Off switch, microphone (audio) on/off.
* **Schedule recording** (Recording Config, same for all cameras): days of the week + start/end time, past midnight allowed.
* Files are cut on the clock (15:00, 15:15, ...). Duration 15 min, 30 min or custom (1-720 min).
* Optional "Make videos smaller" (H.264 light/medium, H.265 strong), encoded while recording so RAM never holds the big original.
* **Record first to**: RAM (fast, no drive wear, best for normal files) or USB drive (for very big files).
* **RAM size**: 128 MB - 4 GB from the panel, applied after "Restart now" (restarts only the container, not the device).

**Saving**
* **Save to USB**: each camera gets its own folder. Optional **auto delete** of old recordings
  (older than N days and/or when the drive is fuller than N %).
* **Cloud upload**: Telegram or Google Drive. Files are converted to streamable MP4, split by size, sent with a thumbnail.
* **Telegram big files**: *Bot* (up to 50 MB per file) or *My account* (up to 2 GB per file, via your own Telegram account).
* If the internet or the cloud is down, or the upload is too slow, files are parked on the USB drive in
  `Pending for upload` and sent later.
* On stop / restart / reboot everything still in RAM is saved to the USB drive first.

**Monitoring**
* Live Logs: upload bar, RAM / USB status, raw log, per-file tracking, down-time history (power cut, graceful shutdown, no internet).
* **Live view**: watch any camera in the browser (low-quality preview, about 5 fps, no sound, stops after 10 minutes).
* Telegram alerts: camera offline (2 min), internet down, USB missing, crash, power cut, shutdown, cloud API errors.

**Downloads**
* Download Recording page: get old recordings back from Telegram or Google Drive onto the USB drive, or browse /
  play / download the videos on the USB drive. Date and AM/PM filters, thumbnails.

**Security & UI**
* Password for Setup and Download pages, auto logout, password reset by Telegram code.
* Light / dark theme.

## Requirements

* A Linux device with **Docker** (Raspberry Pi 3 / 4 / 5, OpenWrt, any ARM or x86 box).
* A USB drive mounted at `/mnt/usb` (needed for USB saving and as a safety buffer).
* Cameras reachable on the local network.

## Install

```sh
git clone https://github.com/<your-user>/CCTV-SYSTEM.git /opt/CCTV-SYSTEM
cd /opt/CCTV-SYSTEM
sh run.sh            # builds the image and starts the container
```

Open `http://<device-ip>:200`. To update later: replace the files and run `sh run.sh` again
(`sh run.sh nobuild` restarts with the existing image).

`RAM_MB=800 sh run.sh` sets the RAM disk size from the command line; normally use the panel
(Recording Config > RAM size). `docker compose up -d --build` also works.

What the container needs (already set in `run.sh`):

| Mount / option                     | Purpose                                                                  |
|------------------------------------|--------------------------------------------------------------------------|
| `--network host`                   | port 200 on the device IP and ONVIF discovery (multicast)                |
| `-v /tmp/cctv-ram:/ram`            | RAM disk created by `run.sh` (can be shared with Samba). `LIVE` = recording now, `PENDING` = waiting for upload. `RAM_SHARE=0` = private tmpfs |
| `-v ./data:/data`                  | settings and tiny state files (SD card)                                  |
| `-v /mnt/usb:/mnt/usb:rslave`      | the USB drive mounted by the host                                        |
| `--stop-timeout 120`               | time to save RAM recordings to USB when the container stops              |
| `--cap-add SYS_RAWIO`              | lets the container put the USB hard drive to sleep (`hdparm` / `sdparm`) |

`boot.sh` recreates the RAM disk at boot (`run.sh` installs it into `/etc/rc.local`) and runs a small helper that
restarts the container when you press **Restart now** in the panel.

## Using the panel

### First start
The home page shows one **Setup** button. After the first setup it shows three tiles:
**Camera Setup**, **Live Logs**, **Download Recording**. To see the first-run Setup button again, stop the container
and delete the `data` folder.

### Camera Setup
**Add Camera** opens **Camera Config** and **Recording Config**.

*Camera Config*: name, RTSP or ONVIF source, microphone, **Test camera** (live preview).
*Recording Config* (all cameras): duration, split size (46 MB default for the bot, 1900 MB in account mode),
Record first to, RAM size, schedule recording, Save to USB / Cloud Upload, Telegram mode, USB auto delete, Make videos smaller.

Changes are saved **only** with the Save button. Close / x / Esc closes the window without saving.

### Telegram
1. Create a bot with BotFather, paste the token, send any message to the bot, press **Detect** to fill the Chat ID.
2. For files over 50 MB switch the toggle to **My account** and press **My Telegram account details**:
   enter API ID + API hash (my.telegram.org > API development tools), your phone number, the login code
   (and the two-step password if you use one), and where to send recordings (`@username`, group link or `me`).
Alerts always go through the bot.

### Google Drive
1. Google Cloud Console: enable the *Google Drive API*.
2. Create an OAuth client of type **TVs and Limited Input devices**; paste Client ID and Secret in the panel.
3. Press **Connect Google Drive**, open the shown link on any device and enter the code.
4. Set the OAuth consent screen to **In production** (in *Testing* mode Google expires the login after 7 days).

Only the narrow `drive.file` permission is used: the container can only see the folder it creates.

### Live Logs
Upload bar, status chips (the hard drive chip: green = active, blue = sleeping, red = not connected), RAM usage bar,
raw log (zoom, full screen), camera tabs, **Down time history**, per-file tracking and the **Live view** button.

### Download Recording
Tabs for **Telegram**, **Google Drive** and **USB drive**. Telegram history needs your own Telegram account
(a bot cannot read old messages). Pick files, **Start downloading**; progress, speed and Cancel are shown,
failed files retry twice, and the drive goes back to sleep afterwards.

### Update (menu `⋮` > Update)
Shows the installed and the newest version on GitHub. **Update now** downloads the newest code (with a download bar), installs it
(second bar) and restarts the container; settings, password and recordings stay. The new code is stored in `data/code`;
**Use the original version** deletes it again. A broken download never replaces a working version. The page cannot change
`run.sh`, `boot.sh` or the Docker image: if the update says new packages are needed, run `sh run.sh` once.
Use `UPDATE_REPO` / `UPDATE_BRANCH` environment variables to update from a fork.

### Security
Setup and Download pages ask for a password (created the first time Setup opens). Auto logout after 30 min / 1 h / 3 h / custom.
Forgot password: a code is sent to your Telegram bot, or run `docker exec CCTV-SYSTEM python -m app.resetpw`.

## How a recording travels

1. Recorded into `RAM:/CCTV-SYSTEM/LIVE` (or the USB buffer); finished files move to `PENDING`.
2. Before each upload the internet and the cloud are checked.
3. OK: converted to streamable MP4, split if needed, uploaded with a thumbnail, deleted from RAM.
4. Problem or too slow: saved on USB in `CCTV-SYSTEM/Pending for upload` and uploaded later.
5. Stop / restart / reboot: live files are closed and everything in RAM goes to the USB drive first.

Slow-upload rule: below 30 KB/s with 4 files waiting, the waiting files go to USB. A single upload that stays slow
for 5 minutes is cancelled and saved to USB unless it gained at least 10 % in the next 5 minutes.

File names: `Cam_1_2026-11-23_11-24-PM.mkv` while recording,
`Cam_1_2026-11-23_11-24-PM_to_11-25-PM.mkv` when finished, `..._part1of3.mp4` for split files.

## RAM sizing

A 15-minute file is `bitrate x 900 s` (a 1 Mbit/s camera is about 110 MB per file). Choose the RAM size to fit your
cameras. If RAM is full the oldest waiting files go to USB; with no USB drive the oldest waiting file is deleted
so recording can continue (an alert is sent).

## Project layout

```
app/          Flask web panel, recorder, uploader, downloader, cleaner (Python)
app/static    panel JavaScript and CSS
app/templates panel pages
tests/        unit, API and end-to-end tests
run.sh        build + start the container
run_app.py    container entry point (uses data/code from the Update page when present)
boot.sh       RAM disk at boot + restart helper
Dockerfile, docker-compose.yml, requirements.txt
```

## Tests

```sh
python3 -m unittest tests.test_system tests.test_units tests.test_sources tests.test_downloader_api tests.test_tg_large
python3 -m pytest -q tests/test_diag.py tests/test_compress.py
python3 tests/e2e.py        # real ffmpeg + fake Telegram, several minutes
```

## Notes

* Keep the panel on your home network and do not expose it to the internet directly.
* Your `data/` folder (tokens, password hash, settings) is never committed; see `.gitignore`.

## License

MIT License, Copyright (c) 2026 Amit Kumar. See the `LICENSE` file.
