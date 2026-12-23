#!/bin/sh
# Boot helper for CCTV-SYSTEM (run.sh installs it into /etc/rc.local, you do not have to run it by hand).
#   sh boot.sh          at every boot: mounts the RAM disk with the size chosen in the panel,
#                       makes /mnt/usb shared, restarts the container and starts the restart helper
#   sh boot.sh watch    helper: the panel's "Restart now" button asks it to restart the container (and resize the RAM disk)
DIR="$(cd "$(dirname "$0")" && pwd)"
DATA="$DIR/data"
RAM_HOST="${RAM_HOST:-/tmp/cctv-ram}"

ram_mb() {
  v="$(cat "$DATA/ram_mb" 2>/dev/null | tr -dc '0-9')"
  [ -n "$v" ] || v="${RAM_MB:-400}"
  echo "$v"
}

apply_ram_and_restart() {
  # the panel's "Restart now": new RAM size + restart of this container only (the device is NOT rebooted)
  mb="$(ram_mb)"
  echo "$(date) restart requested from the panel (RAM ${mb} MB)" >> "$DATA/boot.log"
  rm -f "$DATA/ram_error"
  if is_mounted "$RAM_HOST"; then
    if ! mount -o remount,size="${mb}m" "$RAM_HOST" >> "$DATA/boot.log" 2>&1; then
      echo "The RAM disk could not be resized to ${mb} MB now (the files in it are bigger than that?). It stays as it was." > "$DATA/ram_error"
    fi
  else
    echo "The RAM disk is not mounted at $RAM_HOST." > "$DATA/ram_error"
  fi
  echo "RAM disk now: $(grep " $RAM_HOST " /proc/mounts | tail -1 | cut -c1-120)" >> "$DATA/boot.log"
  echo "size: $(df -m "$RAM_HOST" 2>/dev/null | tail -1 | tr -s ' ' | cut -d' ' -f2) MB (wanted ${mb} MB)" >> "$DATA/boot.log"
  docker restart CCTV-SYSTEM >> "$DATA/boot.log" 2>&1
  echo "$(date) container restarted" >> "$DATA/boot.log"
}

watch() {
  mkdir -p "$DATA"
  echo $$ > "$DATA/watcher.pid"
  rm -f "$DATA/restart_request2"
  while true; do
    touch "$DATA/watcher2_alive"
    if [ -f "$DATA/restart_request2" ]; then
      rm -f "$DATA/restart_request2"
      apply_ram_and_restart
    fi
    sleep 3
  done
}

is_mounted() { grep -q " $1 tmpfs " /proc/mounts 2>/dev/null; }     # "mountpoint" is missing on some OpenWrt images

start_watcher() {
  # stop EVERY running helper, also old versions (they have no pid file and would steal the request): look at /proc
  for d in /proc/[0-9]*; do
    p="${d#/proc/}"
    [ "$p" = "$$" ] && continue
    if tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -q "[b]oot.sh watch"; then kill "$p" 2>/dev/null || true; fi
  done
  rm -f "$DATA/watcher_alive"
  sleep 1
  # no "nohup" on some OpenWrt images: plain background job inside a subshell (setsid when it exists)
  if command -v setsid >/dev/null 2>&1; then
    setsid sh "$DIR/boot.sh" watch >>"$DATA/boot.log" 2>&1 < /dev/null &
  else
    ( sh "$DIR/boot.sh" watch >>"$DATA/boot.log" 2>&1 < /dev/null & )
  fi
}

if [ "$1" = "watch" ]; then watch; exit 0; fi

mkdir -p "$DATA" "$RAM_HOST" /mnt/usb
start_watcher            # first of all: the panel's "Restart now" button needs it
if ! is_mounted "$RAM_HOST"; then
  mount -t tmpfs -o "size=$(ram_mb)m,mode=1777" tmpfs "$RAM_HOST"
else
  mount -o remount,size="$(ram_mb)m" "$RAM_HOST" 2>/dev/null || true
fi
mount --make-rshared / 2>/dev/null || true

if [ "$1" != "nostart" ] && command -v docker >/dev/null 2>&1; then
  i=0
  while ! docker info >/dev/null 2>&1 && [ $i -lt 60 ]; do sleep 2; i=$((i+1)); done
  if docker inspect CCTV-SYSTEM >/dev/null 2>&1; then
    docker restart CCTV-SYSTEM >/dev/null 2>&1 || docker start CCTV-SYSTEM >/dev/null 2>&1 || true
  fi
fi
