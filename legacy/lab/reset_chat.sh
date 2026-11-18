#!/bin/sh
# Empty Mika's personal-assistant chat (the JSON file is moved aside, not deleted) and relaunch the app.
cd /root/superline-legacy
A="./platform-tools/adb -s 127.0.0.1:5555"
$A shell am force-stop com.wangzan101.mika </dev/null
$A shell "su 0 sh -c 'cd /data/data/com.wangzan101.mika/files/personal && [ -f main-v1.json ] && mv main-v1.json /data/local/tmp/main-v1.$(date +%s).json; ls'" </dev/null
$A shell am start -n com.wangzan101.mika/.ui.MainActivity </dev/null >/dev/null 2>&1
sleep 5
python3 ui.py texts | head -12
