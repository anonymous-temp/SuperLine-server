#!/bin/bash
# Read-only plan: compute hashes with a candidate .env (INTERNAL_USERS=superline-svc) and list unfinished runs.
set -euo pipefail
cd /srv/evimed-science/current/OpenScience/deploy/web
grep -c '^OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=' .env || true
cp -p .env /tmp/sl-env-candidate; chmod 600 /tmp/sl-env-candidate
python3 - /tmp/sl-env-candidate <<'PY'
import re,sys
p=sys.argv[1]; lines=open(p,encoding='utf-8').read().splitlines(); out=[]; done=False
for l in lines:
    if re.match(r'^OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=',l):
        if not done: out.append('OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=superline-svc'); done=True
        continue
    out.append(l)
if not done: out.append('OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=superline-svc')
open(p,'w',encoding='utf-8').write('\n'.join(out)+'\n')
PY
COMPOSE_PROFILES="$(env -u COMPOSE_PROFILES node --env-file=.env -e 'process.stdout.write(process.env.COMPOSE_PROFILES || "backup,monitoring,receipt,web-search")')"
case "$(env -u OPEN_SCIENCE_VCR_ENABLED node --env-file=.env -e 'process.stdout.write(String(process.env.OPEN_SCIENCE_VCR_ENABLED || "").trim().toLowerCase())')" in true|1|yes|on) case ",${COMPOSE_PROFILES}," in *,vcr,*) ;; *) COMPOSE_PROFILES="${COMPOSE_PROFILES},vcr";; esac;; esac
export COMPOSE_PROFILES
FILES=$(docker inspect web-open-science-web-1 --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}')
ARGS=(docker compose -p web --project-directory /srv/evimed-science/current/OpenScience/deploy/web --env-file /tmp/sl-env-candidate)
IFS=, read -ra FA <<< "$FILES"; for f in "${FA[@]}"; do ARGS+=(-f "$f"); done
"${ARGS[@]}" config --hash '*' 2>/dev/null | while read -r svc hash; do
  c=$(docker ps -a --filter "label=com.docker.compose.project=web" --filter "label=com.docker.compose.service=$svc" --format '{{.Names}}' | head -1)
  have=""; [ -n "$c" ] && have=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$c")
  [ "$hash" = "$have" ] || echo "WOULD CHANGE  $svc"
done
DATA=$(docker inspect web-open-science-web-1 --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}')
echo "data=$DATA"
python3 - "$DATA" <<'PY'
import glob,json,os,sys,time
root=sys.argv[1]; now=time.time(); open_runs=[]
for f in glob.glob(os.path.join(root,'users/*/projects/*/.openscience/runs.jsonl')):
    if now-os.path.getmtime(f)>6*3600: continue
    started={}; 
    for line in open(f,encoding='utf-8',errors='replace'):
        try: o=json.loads(line)
        except Exception: continue
        rid=o.get('runId') or o.get('id'); ev=o.get('event') or o.get('type') or o.get('status')
        if not rid: continue
        if ev in ('started','start','running'): started[rid]=o.get('at') or o.get('ts')
        elif ev in ('finished','completed','failed','cancelled','canceled','stopped','error','done','interrupted'): started.pop(rid,None)
    for rid,at in started.items(): open_runs.append((f.split('/users/')[1].split('/.openscience')[0],rid,at))
print('recent ledgers checked; unfinished runs:',len(open_runs))
for r in open_runs[:20]: print('  ',r)
PY
docker ps --format '{{.Names}} {{.Status}}' | grep -E '^open-science-' | grep -v -E 'web|backup|receipt|controller' | head
