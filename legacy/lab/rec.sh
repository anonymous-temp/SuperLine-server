#!/bin/sh
# Record the phone screen in back-to-back segments (screenrecord stops at 180 s on its own).
#   sh rec.sh start <name>     sh rec.sh stop
# Each segment's start time (host epoch seconds) is appended to rec/<name>.starts .
cd /root/superline-legacy
A="./platform-tools/adb -s 127.0.0.1:5555"
mkdir -p rec
if [ "$1" = start ]; then
  rm -f rec/stop
  $A shell mkdir -p /sdcard/rec </dev/null
  ( n=0
    while [ ! -f rec/stop ]; do
      n=$((n+1)); f=$(printf '%s-%02d.mp4' "$2" $n)
      echo "$f $(date +%s.%N)" >> "rec/$2.starts"
      $A shell screenrecord --size 720x1560 --bit-rate 3000000 --time-limit 170 "/sdcard/rec/$f" </dev/null >/dev/null 2>&1
    done ) </dev/null >/dev/null 2>&1 &
  echo $! > rec/loop.pid
  echo "recording $2"
else
  touch rec/stop
  $A shell pkill -INT screenrecord </dev/null
  sleep 2
  kill "$(cat rec/loop.pid)" 2>/dev/null
  $A shell ls -la /sdcard/rec </dev/null | tail -8
fi
