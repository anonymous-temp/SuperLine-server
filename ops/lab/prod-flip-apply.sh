#!/bin/bash
# Apply: OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=superline-svc on the live release .env, recreate open-science-web only.
# Rollback: cp -p .env.before-superline-20261118 .env && same compose up command.
set -euo pipefail
cd /srv/evimed-science/current/OpenScience/deploy/web
[ -f .env.before-superline-20261118 ] || cp -p .env .env.before-superline-20261118
cp -p /tmp/sl-env-candidate .env.new && chown root:root .env.new && chmod 600 .env.new && mv .env.new .env
grep -c '^OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS=superline-svc$' .env
COMPOSE_PROFILES="$(env -u COMPOSE_PROFILES node --env-file=.env -e 'process.stdout.write(process.env.COMPOSE_PROFILES || "backup,monitoring,receipt,web-search")')"
case "$(env -u OPEN_SCIENCE_VCR_ENABLED node --env-file=.env -e 'process.stdout.write(String(process.env.OPEN_SCIENCE_VCR_ENABLED || "").trim().toLowerCase())')" in true|1|yes|on) case ",${COMPOSE_PROFILES}," in *,vcr,*) ;; *) COMPOSE_PROFILES="${COMPOSE_PROFILES},vcr";; esac;; esac
export COMPOSE_PROFILES
FILES=$(docker inspect web-open-science-web-1 --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}')
ARGS=(docker compose -p web --project-directory /srv/evimed-science/current/OpenScience/deploy/web)
IFS=, read -ra FA <<< "$FILES"; for f in "${FA[@]}"; do ARGS+=(-f "$f"); done
t0=$(date +%s)
"${ARGS[@]}" up -d --no-deps open-science-web 2>&1 | tail -3
for i in $(seq 1 90); do
  h=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' web-open-science-web-1 2>/dev/null || echo missing)
  [ "$h" = healthy ] && break; sleep 2
done
echo "health=$h after $(( $(date +%s) - t0 ))s"
docker exec web-open-science-web-1 printenv OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS
