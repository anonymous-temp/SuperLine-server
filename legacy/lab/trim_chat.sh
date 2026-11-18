#!/bin/sh
# Cut Mika's personal chat back to its first N messages (and drop tasks no kept message refers to), then relaunch.
#   sh trim_chat.sh <N>
cd /root/superline-legacy
A="./platform-tools/adb -s 127.0.0.1:5555"
P=/data/data/com.wangzan101.mika/files/personal
$A shell am force-stop com.wangzan101.mika </dev/null
$A shell "su 0 cat $P/main-v1.json" </dev/null > /tmp/mr-main.json
cp /tmp/mr-main.json "rec/main-v1.before-trim.$(date +%s).json"
python3 - "$1" <<'PY'
import json, sys
d = json.load(open("/tmp/mr-main.json"))
d["messages"] = d["messages"][:int(sys.argv[1])]
keep = {m.get("taskId") for m in d["messages"]}
if isinstance(d.get("tasks"), list):
    d["tasks"] = [t for t in d["tasks"] if (t.get("id") or t.get("taskId")) in keep]
elif isinstance(d.get("tasks"), dict):
    d["tasks"] = {k: v for k, v in d["tasks"].items() if k in keep}
json.dump(d, open("/tmp/mr-main.new.json", "w"), ensure_ascii=False)
print("kept", len(d["messages"]), "messages,", len(d["tasks"]), "tasks")
PY
$A push /tmp/mr-main.new.json /data/local/tmp/main-v1.json </dev/null >/dev/null
$A shell "su 0 sh -c 'O=\$(stat -c %u:%g $P/main-v1.json); cp /data/local/tmp/main-v1.json $P/main-v1.json; chown \$O $P/main-v1.json; chmod 600 $P/main-v1.json; rm /data/local/tmp/main-v1.json'" </dev/null
$A shell am start -n com.wangzan101.mika/.ui.MainActivity </dev/null >/dev/null 2>&1
sleep 5
python3 ui.py texts | cut -c1-120 | tail -8
