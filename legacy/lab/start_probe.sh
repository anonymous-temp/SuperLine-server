#!/bin/sh
# Start (or restart) the MCP probe server; the pid is kept in a file so nothing is matched by name.
cd /root/superline-legacy
[ -s .probe-token ] || { python3 -c "import secrets; print(secrets.token_urlsafe(24))" > .probe-token; chmod 600 .probe-token; }
[ -s probe.pid ] && kill "$(cat probe.pid)" 2>/dev/null
setsid nohup python3 mcp_probe.py 172.17.0.1 8790 .probe-token </dev/null > mcp_probe.log 2>&1 &
echo $! > probe.pid
sleep 2
curl -s -m 5 -X POST http://172.17.0.1:8790/mcp -H "Authorization: Bearer $(cat .probe-token)" -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | cut -c1-160
echo
