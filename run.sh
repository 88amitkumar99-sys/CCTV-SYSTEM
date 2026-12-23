#!/bin/sh
# Build and (re)start CCTV-SYSTEM with plain "docker run" (no docker-compose needed).
# Usage:  sh run.sh            build + start
#         sh run.sh nobuild    start with the existing image
set -e
cd "$(dirname "$0")"

# Size of the RAM disk: the panel (Recording Config > RAM size) stores it in data/ram_mb and it is used after the next restart from the panel (or a reboot).
# RAM_MB=800 sh run.sh  sets it from the command line instead.
mkdir -p data
if [ -n "$RAM_MB" ]; then echo "$RAM_MB" > data/ram_mb; fi
RAM_MB="$(cat data/ram_mb 2>/dev/null | tr -dc '0-9')"
RAM_MB="${RAM_MB:-400}"

if [ "$1" != "nobuild" ]; then
  docker build --network=host -t cctv-system:latest .   # --network=host: no DNS errors while building
fi

# RAM disk on the Pi itself (so that Samba can share it as "RAM"). RAM_SHARE=0 keeps it private inside the container.
RAM_HOST="${RAM_HOST:-/tmp/cctv-ram}"
if [ "${RAM_SHARE:-1}" = "1" ]; then
  mkdir -p "$RAM_HOST"
  if grep -q " $RAM_HOST tmpfs " /proc/mounts 2>/dev/null; then
    mount -o remount,size="${RAM_MB}m" "$RAM_HOST" 2>/dev/null || true
  else
    mount -t tmpfs -o "size=${RAM_MB}m,mode=1777" tmpfs "$RAM_HOST"
    RAM_NEW=1
  fi
  RAM_OPT="-v $RAM_HOST:/ram"
else
  RAM_OPT="--tmpfs /ram:rw,size=${RAM_MB}m,mode=1777"
fi

# A Samba container that was started before the RAM disk existed still sees the empty folder: restart it once.
if [ "${RAM_NEW:-0}" = "1" ]; then
  for c in $(docker ps --format '{{.Names}}' 2>/dev/null | grep -i samba || true); do
    echo "Restarting $c so that it can see the RAM disk..."
    docker restart "$c" >/dev/null 2>&1 || true
  done
fi

# Boot helper: sets the RAM disk size at every boot and lets the panel's "Restart now" button work.
if [ -f /etc/rc.local ] && ! grep -q "CCTV-SYSTEM/boot.sh\|$(pwd)/boot.sh" /etc/rc.local; then
  sed -i "/^exit 0/i sh $(pwd)/boot.sh >/dev/null 2>&1 &" /etc/rc.local 2>/dev/null && echo "Added boot.sh to /etc/rc.local"
fi
sh "$(pwd)/boot.sh" nostart >/dev/null 2>&1 || true      # starts the restart helper now
sleep 2
if [ -f data/watcher2_alive ] && [ -n "$(find data/watcher2_alive -mmin -1 2>/dev/null)" ]; then
  echo "Restart helper: running"
else
  echo "Restart helper: NOT running (see data/boot.log) - the panel's Restart now button will not work"
fi

docker rm -f CCTV-SYSTEM >/dev/null 2>&1 || true
mkdir -p data

# OpenWrt mounts "/" as private, and Docker then refuses ":rslave" ("not a shared or slave mount").
# Make the mounts shared (harmless, lost at reboot, run.sh does it again); fall back to a plain mount if that fails.
mkdir -p /mnt/usb
mount --make-rshared / 2>/dev/null || true
# After a reboot Docker restarts the container BEFORE the mounts are shared again ("is not a shared or slave mount").
# Do the same command at every boot (OpenWrt: /etc/rc.local), once.
if [ -f /etc/rc.local ] && ! grep -q "make-rshared" /etc/rc.local; then
  sed -i '/^exit 0/i mount --make-rshared /' /etc/rc.local 2>/dev/null && echo "Added 'mount --make-rshared /' to /etc/rc.local"
fi
if docker run --rm -v /mnt/usb:/mnt/usb:rslave --entrypoint true cctv-system:latest >/dev/null 2>&1; then
  USB_MOUNT="/mnt/usb:/mnt/usb:rslave"
else
  echo "Note: /mnt/usb cannot be mounted as rslave here, using a plain mount."
  echo "      If the USB drive is plugged in AFTER the start, restart the container (sh run.sh nobuild)."
  USB_MOUNT="/mnt/usb:/mnt/usb"
fi

docker run -d \
  --name CCTV-SYSTEM \
  --restart unless-stopped \
  --network host \
  --init \
  --stop-timeout 120 \
  $RAM_OPT \
  --cap-add MKNOD --cap-add SYS_RAWIO \
  --device-cgroup-rule 'b 8:* rmw' \
  -e TZ="${TZ:-Asia/Kolkata}" \
  -e PORT="${PORT:-200}" \
  -v "$(pwd)/data:/data" \
  -v "$USB_MOUNT" \
  cctv-system:latest

echo "CCTV-SYSTEM started. Open  http://<pi-ip>:${PORT:-200}"
