#!/usr/bin/env bash
# Prepare a reviewable merge of all upstream changes without modifying the installed app.
set -euo pipefail
cd "${1:?Usage: prepare-upstream.sh /path/to/android-repo}"
url=${SUPERLINE_UPSTREAM_URL:-https://github.com/wangzan101/Mika.git}
git fetch --quiet --no-tags "$url" refs/heads/main:refs/remotes/mika/main
base=$(git rev-parse refs/heads/superline)
upstream=$(git rev-parse refs/remotes/mika/main)
if git merge-base --is-ancestor "$upstream" "$base"; then
    echo "Released branch contains upstream $upstream."
    exit 0
fi
ref="refs/heads/upstream-review/${base:0:12}-${upstream:0:12}"
if git show-ref --verify --quiet "$ref"; then
    echo "Existing review branch: ${ref#refs/heads/}"
    exit 0
fi
if ! result=$(git merge-tree --write-tree --name-only "$base" "$upstream"); then
    echo "Upstream $upstream requires conflict resolution against $base." >&2
    echo "$result" >&2
    exit 1
fi
tree=${result%%$'\n'*}
merge=$(git commit-tree "$tree" -p "$base" -p "$upstream" -m "Integrate Mika upstream ${upstream:0:12} for release testing")
git update-ref "$ref" "$merge" ""
echo "Ready for release tests: ${ref#refs/heads/}"
