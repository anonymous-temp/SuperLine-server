#!/bin/bash
# Build the managed Super-Line APK with the real device token (read here on the lab, never printed) via buildd lane "release".
set -e
TOK=$(python3 -c "import json;print(next(iter(json.load(open('/root/superline/secrets/devices.json')))))")
curl -sS --max-time 2400 -X POST --data-binary @/tmp/sl-app-src.tgz -H "Content-Type: application/gzip" \
  "http://127.0.0.1:18800/build?lane=release&task=assemble&props=superlineBaseUrl=${SUPERLINE_APK_BASE:-https://85.189.66.192},superlineDeviceToken=$TOK" \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print('OK' if d['ok'] else 'FAILED', d['rc'], d['build_s'], d['queued_s']); print('\n'.join(d['errors'][:20]))"
ls -la /root/superline/buildd/release/app/build/outputs/apk/debug/
