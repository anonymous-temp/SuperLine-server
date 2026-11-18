#!/bin/sh
# Type a (Chinese) message into the focused text field of the Android container and press send.
#   sh say.sh "<message>"
cd /root/superline-legacy
A="./platform-tools/adb -s 127.0.0.1:5555"
python3 ui.py tapedit 0 >/dev/null
sleep 1
B64=$(printf '%s' "$1" | base64 -w0)
$A shell am broadcast -a ADB_INPUT_B64 --es msg "$B64" >/dev/null
sleep 1
python3 ui.py tap "发送" >/dev/null && echo "sent"
