# CCTV-SYSTEM - runs on a Raspberry Pi 3 (arm64 or armv7) under OpenWrt + Docker.
# Build it ON the Pi so the image matches its CPU.  --network=host avoids DNS errors during the build:
#   docker build --network=host -t cctv-system:latest .
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Kolkata \
    PORT=200 \
    DATA_DIR=/data \
    RAM_DIR=/ram \
    USB_ROOT=/mnt/usb

# ffmpeg      : recording, MP4 conversion, thumbnails, live preview
# hdparm/sdparm: put the USB hard drive to sleep
# smartmontools: read the drive state (active / sleeping) without waking it  (smartctl -n standby)
# iproute2    : find the LAN interfaces for ONVIF discovery
# tzdata      : correct local time (file names, clock-aligned recording)
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg hdparm sdparm smartmontools iproute2 tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run_app.py .

# /data = configuration, small state files and logs (SD card). Videos never go there.
VOLUME ["/data"]
EXPOSE 200

HEALTHCHECK --interval=60s --timeout=8s --start-period=30s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','200'), timeout=5)"

STOPSIGNAL SIGTERM
CMD ["python", "run_app.py"]
