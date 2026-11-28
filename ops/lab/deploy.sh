#!/bin/bash
# Commander-only: push the server repo's main (or a given ref) to the lab and (re)start the service.
# deploy.sh [ref]   — ships `git archive <ref>` (no .venv, no var, no secrets) to /root/superline/server/releases/<sha>
set -euo pipefail
REF=${1:-main}; R=/home/coder/evimed-wt/superline/server
SHA=$(git -C $R rev-parse --short=10 "$REF")
D=/root/superline/server/releases/$SHA
git -C $R archive --format=tar "$REF" | ssh evimed-lab "mkdir -p $D && tar -x -C $D"
ssh evimed-lab "set -e; cd /root/superline/server
  [ -x venv/bin/python ] || python3 -m venv venv
  venv/bin/pip install -q --disable-pip-version-check -e $D 2>&1 | tail -2
  ln -sfn $D current
  cat > /etc/systemd/system/superline.service <<UNIT
[Unit]
Description=Super-Line server
After=network-online.target docker.service

[Service]
WorkingDirectory=/root/superline/server/current
Environment=SUPERLINE_HOME=/root/superline/var
Environment=SUPERLINE_SECRETS_DIR=/root/superline/secrets
Environment=SUPERLINE_PORT=8791
Environment=SUPERLINE_BIND=0.0.0.0
Environment=SUPERLINE_PUBLIC_BASE=http://172.17.0.1:8791
EnvironmentFile=-/root/superline/server.env
ExecStart=/root/superline/server/venv/bin/python -m superline serve
Restart=on-failure
RestartSec=3
MemoryMax=3G
Nice=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload; systemctl enable -q superline; systemctl restart superline; sleep 4
  systemctl is-active superline; curl -fsS -m 5 http://127.0.0.1:8791/healthz; echo"
echo "$(date -u +%FT%TZ) DEPLOY lab $SHA" >> /home/coder/evimed-wt/superline/STATUS
