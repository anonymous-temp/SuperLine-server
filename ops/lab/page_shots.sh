#!/bin/bash
# Mobile screenshots of the patient pages and hospital (prints no secrets).
set -e
cd /root/superline/browser
DEV=$(python3 -c "import json;print(next(iter(json.load(open('/root/superline/secrets/devices.json')))))")
mkdir -p /root/superline/shots
for page in trajectory memory foryou; do
  URL=$(curl -s -H "Authorization: Bearer $DEV" "http://127.0.0.1:8791/app/v1/page-link?page=$page" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('url') or d.get('data',{}).get('url'))" | sed 's#http://172.17.0.1:8791#http://127.0.0.1:8791#')
  timeout 90 venv/bin/python shot.py "$URL" /root/superline/shots/m-$page.png --size 412x915 --mobile --wait 6 | head -5
done
timeout 60 venv/bin/python shot.py http://127.0.0.1:8791/hospital/ /root/superline/shots/hospital.png --size 412x915 --mobile --wait 2 | head -3
ls -la /root/superline/shots/
