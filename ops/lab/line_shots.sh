#!/bin/bash
# Screenshots of Line 星图 (flat and forced 3D) on the running lab server; prints no secrets.
cd /root/superline/browser
OP=$(cat /root/superline/secrets/operator.token)
timeout 150 venv/bin/python shot.py "http://127.0.0.1:8791/line/2d?k=$OP" /root/superline/shots/line-2d.png --wait 14 --eval "JSON.stringify(window.__lineStats||null)" 2>&1 | grep -v "^warning" | head -8
timeout 200 venv/bin/python shot.py "http://127.0.0.1:8791/static/line/space/index.html?force3d=1&k=$OP" /root/superline/shots/line-3d.png --wait 20 --eval "JSON.stringify(window.__lineStats||null)" 2>&1 | grep -v "^warning" | head -8
timeout 200 venv/bin/python shot.py "http://127.0.0.1:8791/line/?k=$OP" /root/superline/shots/line-main.png --wait 16 --eval "JSON.stringify(window.__lineStats||null)" 2>&1 | grep -v "^warning" | head -8
