#!/usr/bin/env bash
# Build the public app from a source tarball through the lab's serialized Gradle service.
set -euo pipefail
archive=${1:?Usage: release_build_r19.sh /path/to/source.tar.gz}
test -s "$archive"
url=${SUPERLINE_APK_BASE:-https://85.189.66.192}
[[ "$url" =~ ^https://[a-zA-Z0-9.:/-]+$ ]]
export JAVA_HOME=/opt/jdk17
export PATH="$JAVA_HOME/bin:$PATH"
curl --fail-with-body --silent --show-error --max-time 5400 \
    --data-binary "@$archive" -H 'Content-Type: application/gzip' \
    "http://127.0.0.1:18800/build?lane=release-r19&task=release&props=superlineBaseUrl=$url" |
    python3 -c 'import json, sys
result = json.load(sys.stdin)
if not result.get("ok"):
    raise SystemExit(result.get("error", "Release build failed; inspect the lab build service."))
print("Release built in", result["build_s"], "s")'
dir=/root/superline/buildd/release-r19/app/build/outputs/apk/release
for variant in universal arm64-v8a; do
    apk="$dir/app-$variant-release.apk"
    /opt/android-sdk/build-tools/36.0.0/apksigner verify "$apk"
    printf '%s\n' "$apk"
done
