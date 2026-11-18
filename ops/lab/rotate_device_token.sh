#!/bin/bash
# Replace 周叔's device token (old one was printed once in a tester's session). Prints nothing secret.
set -e
cd /root/superline/secrets
cp -p devices.json devices.json.bak-$(date -u +%Y%m%dT%H%M%SZ)
python3 - <<'PY'
import json, os, secrets
p = "/root/superline/secrets/devices.json"
new = {secrets.token_urlsafe(24): "P000043"}
tmp = p + ".new"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, json.dumps(new).encode()); os.close(fd); os.replace(tmp, p)
print("rotated: 1 device token for P000043")
PY
rm -f devices.json.bak-*   # do not keep the leaked token around
