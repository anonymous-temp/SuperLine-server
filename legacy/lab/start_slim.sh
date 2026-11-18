#!/bin/sh
# (Re)start the slim service on the docker bridge and on localhost. The pid file avoids pkill matching this shell.
cd /root/superline-legacy
for f in probe.pid slim.pid; do [ -f $f ] && kill "$(cat $f)" 2>/dev/null; rm -f $f; done
sleep 1
SLIM_TODAY=${SLIM_TODAY:-2026-11-18} setsid nohup python3 slim/slim.py data/cohort/cohort.json point-dictionary.json .probe-token 8790 172.17.0.1 127.0.0.1 </dev/null > slim.log 2>&1 &
echo $! > slim.pid
sleep 1.5
curl -s -m 5 http://127.0.0.1:8790/api/back | python3 -c 'import json,sys; s=json.load(sys.stdin); print("slim up:", s["now"], "day", s["day"], "ledger", s["ledger_size"])'
