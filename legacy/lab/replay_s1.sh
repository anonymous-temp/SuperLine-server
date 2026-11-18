#!/bin/sh
# Re-apply scene one's two writes after a service restart, so later scenes start from the same ledger.
cd /root/superline-legacy
call() { curl -s -m 10 -X POST http://127.0.0.1:8790/mcp -H "Authorization: Bearer $(cat .probe-token)" -H 'Content-Type: application/json' \
  -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["isError"])'; }
call checkin_add '{"nocturia":3,"pads":2,"pfmt_sets":2,"leak_when":["咳嗽/打喷嚏时"]}'
call scale_submit '{"scale":"ICIQ","answers":{"q1":"约每天一次（3分）","q2":"少量漏尿（2分）","q3":4}}'
call forecast_get '{"pfmt_sets_per_day":3}'
