#!/bin/bash
# Read-only: reproduce compose config hashes of project `web` exactly like host-release-switch.sh and compare with running containers.
set -euo pipefail
REL=$(readlink -f /srv/evimed-science/current); cd /srv/evimed-science/current/OpenScience/deploy/web
COMPOSE_PROFILES="$(env -u COMPOSE_PROFILES node --env-file=.env -e 'process.stdout.write(process.env.COMPOSE_PROFILES || "backup,monitoring,receipt,web-search")')"
case "$(env -u OPEN_SCIENCE_VCR_ENABLED node --env-file=.env -e 'process.stdout.write(String(process.env.OPEN_SCIENCE_VCR_ENABLED || "").trim().toLowerCase())')" in true|1|yes|on) case ",${COMPOSE_PROFILES}," in *,vcr,*) ;; *) COMPOSE_PROFILES="${COMPOSE_PROFILES},vcr";; esac;; esac
export COMPOSE_PROFILES
FILES=$(docker inspect web-open-science-web-1 --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}')
ARGS=(docker compose -p web --project-directory /srv/evimed-science/current/OpenScience/deploy/web)
IFS=, read -ra FA <<< "$FILES"; for f in "${FA[@]}"; do ARGS+=(-f "$f"); done
echo "profiles=$COMPOSE_PROFILES files=${#FA[@]}"
"${ARGS[@]}" config --hash '*' 2>/dev/null | while read -r svc hash; do
  c=$(docker ps -a --filter "label=com.docker.compose.project=web" --filter "label=com.docker.compose.service=$svc" --format '{{.Names}}' | head -1)
  have=""; [ -n "$c" ] && have=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$c")
  if [ "$hash" = "$have" ]; then echo "same  $svc"; else echo "DIFF  $svc (${c:-no container})"; fi
done
