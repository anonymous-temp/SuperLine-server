#!/bin/sh
# Rebuild the ledger as it stood at the end of scene three: restart, scene one's writes, the two bookings, two days forward, the lab report.
cd /root/superline-legacy
sh start_slim.sh && sh replay_s1.sh >/dev/null
B=http://127.0.0.1:8790
call() { curl -s -m 10 -X POST $B/mcp -H "Authorization: Bearer $(cat .probe-token)" -H 'Content-Type: application/json' \
  -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}" >/dev/null; }
call plan_rollout '{"date":"2026-11-19"}'
curl -s -o /dev/null "$B/hospital/hold?svc=lab&d=2026-11-19&t=07:30"
curl -s -o /dev/null "$B/hospital/hold?svc=inject&d=2026-11-19&t=08:00"
curl -s -o /dev/null -X POST "$B/hospital/confirm"
curl -s -o /dev/null -X POST $B/admin/advance -d '{"days":2}'
call lab_add '{"report_date":"2026-11-19","items":[{"name":"空腹血糖 GLU","value":6.9},{"name":"谷丙转氨酶 ALT","value":31},{"name":"谷草转氨酶 AST","value":27},{"name":"肌酐 CR","value":62.1},{"name":"尿素 UREA","value":5.61},{"name":"尿酸 UA","value":381},{"name":"总胆固醇 TC","value":5.32},{"name":"甘油三酯 TG","value":1.64}]}'
curl -s $B/api/back | python3 -c 'import json,sys; s=json.load(sys.stdin); print("restored:", s["now"], "day", s["day"], "bookings", len(s["bookings"]), "reports", [r["seen"] for r in s["reports"]], "new facts", s["ledger_new"])'
