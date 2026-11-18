#!/bin/sh
# Send one task to Mika through its computer-connection API and print the outcome.
#   sh task.sh "<goal>" [max_rounds]
cd /root/superline-legacy
T=$(cat .mika-token); H="Authorization: Bearer $T"; B=http://127.0.0.1:8765/api/v1
BODY=$(python3 -c 'import json,sys; print(json.dumps({"goal": sys.argv[1]}, ensure_ascii=False))' "$1")
R=$(curl -s -m 20 -X POST $B/tasks -H "$H" -H "Content-Type: application/json" -d "$BODY")
ID=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("task_id",""))' 2>/dev/null)
[ -z "$ID" ] && { echo "start failed: $R" | cut -c1-300; exit 1; }
N=${2:-8}; i=0
while [ $i -lt $N ]; do
  i=$((i+1))
  W=$(curl -s -m 60 -X POST "$B/tasks/$ID/wait" -H "$H" -H "Content-Type: application/json" -d '{"timeout_s":45}')
  S=$(echo "$W" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))' 2>/dev/null)
  case "$S" in done|failed|cancelled|interrupted|waiting_for_answer|needs_you) break;; esac
done
curl -s -m 20 "$B/tasks/$ID" -H "$H" | python3 -c '
import json,sys
j=json.load(sys.stdin)
for k in ("status","question","options","answer","error","progress"):
    if j.get(k): print(k, ":", str(j[k])[:1200])
print("elapsed_s:", round((j.get("ended_at_ms") or j.get("updated_at_ms") or 0)/1000 - j.get("started_at_ms",0)/1000, 1) if j.get("ended_at_ms") or j.get("updated_at_ms") else "n/a", "| task:", j.get("task_id"))'
