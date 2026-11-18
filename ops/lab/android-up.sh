#!/usr/bin/env bash
# Idempotent bring-up of the shared Android container. Never recreates it.
ADB=/root/mingri-demo/platform-tools/adb
DEV=127.0.0.1:5555
C=mingri-android
a() { "$ADB" -s "$DEV" shell "$@"; }

# (a) swap
for f in /swapfile /swapfile2; do
  [ -f "$f" ] && ! swapon --show=NAME --noheadings | grep -qx "$f" && swapon "$f" 2>&1 | sed "s|^|swapon: |"
done

# (b) binder
if [ ! -e /dev/binder ]; then modprobe binder_linux devices="binder,hwbinder,vndbinder"; fi
chmod 666 /dev/binder /dev/hwbinder /dev/vndbinder 2>/dev/null

# (c) container (start only, never recreate)
state=$(docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null)
if [ "$state" != "true" ]; then
  [ -z "$state" ] && { echo "container $C does not exist; refusing to create"; exit 2; }
  docker start "$C"
fi

# (d) wait for boot
"$ADB" connect "$DEV" >/dev/null 2>&1
ok=0
for i in $(seq 1 90); do
  [ "$(a getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ] && { ok=1; break; }
  "$ADB" connect "$DEV" >/dev/null 2>&1; sleep 4
done
[ $ok = 1 ] || { echo "boot not completed"; exit 3; }

# (e) lmkd: the real lmkd is stopped (it spun at 100% CPU and killed apps), and ActivityManager then deadlocks
#     waiting for an lmkd connection -> watchdog kills system_server. Keep the host-side stub running instead
#     (it accepts the connection and never kills anything). Root cause found 2026-11-18.
a "su 0 stop lmkd" >/dev/null 2>&1
if ! { [ -f /root/superline/t4/lmkd_stub.pid ] && kill -0 $(cat /root/superline/t4/lmkd_stub.pid) 2>/dev/null; }; then
  (cd /root/superline/t4 && setsid nohup python3 lmkd_stub.py </dev/null >>/root/superline/t4/lmkd_stub.log 2>&1 & echo $! > /root/superline/t4/lmkd_stub.pid)
fi

# (e2) keep-awake + resilience (idempotent)
a "su 0 settings put global stay_on_while_plugged_in 7; su 0 dumpsys battery set ac 1; su 0 settings put system screen_off_timeout 2147483647; su 0 settings put global window_animation_scale 0; su 0 settings put global transition_animation_scale 0; su 0 settings put global animator_duration_scale 0; su 0 settings put secure default_input_method com.android.adbkeyboard/.AdbIME; su 0 input keyevent KEYCODE_WAKEUP; su 0 wm dismiss-keyguard" >/dev/null 2>&1
# re-enable accessibility service of whichever Mika/Super-Line build is installed (binding dies after system_server restarts)
svcs=""
for pk in com.superline.app.dev com.wangzan101.mika.dev com.wangzan101.mika; do
  a pm list packages "$pk" | tr -d "\r" | grep -qx "package:$pk" && { svcs="$pk/com.wangzan101.mika.a11y.MikaAccessibilityService"; break; }
done
if [ -n "$svcs" ]; then
  a "su 0 settings put secure enabled_accessibility_services $svcs; su 0 settings put secure accessibility_enabled 1" >/dev/null 2>&1
fi
# /sdcard health: Invalid argument means FUSE/sdcardfs broke after a userspace restart -> restart container once and re-run
if a "ls /sdcard >/dev/null" 2>&1 | grep -q "Invalid argument"; then
  if [ -z "${ANDROID_UP_RETRIED:-}" ]; then echo "sdcard broken, restarting container"; docker restart "$C" >/dev/null; exec env ANDROID_UP_RETRIED=1 bash "$0"; fi
fi
# container soft memory protection + cpu priority (docker update, no recreate)
docker update --memory-reservation 3g --cpu-shares 4096 "$C" >/dev/null 2>&1

# (f) logd CPU over 10 s (utime+stime ticks, CLK_TCK=100)
ticks() { a 'cat /proc/$(pidof logd)/stat' | tr -d '\r' | awk '{print $14+$15}'; }
t1=$(ticks); sleep 10; t2=$(ticks)
logd_cpu=$(awk -v a="$t1" -v b="$t2" 'BEGIN{printf "%.1f", (b-a)/10}')

# (g) summary
lmkd=$(a getprop init.svc.lmkd | tr -d '\r')
mem=$(free -m | awk '/Mem/{print $7"MB avail"}')
disk=$(df -h / | awk 'NR==2{print $4" free"}')
stock=$(a pm list packages | grep -E "mika|superline" | tr -d '\r' | tr '\n' ' ')
echo "android-up: container=running boot=ok lmkd=$lmkd logd_cpu=${logd_cpu}% host_mem=$mem disk=$disk pkgs=[$stock]"
