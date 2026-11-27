#!/usr/bin/env bash
# Generate the persistent lab key and its root-only Gradle properties once.
set -euo pipefail
umask 077
dir=/root/superline/secrets
key="$dir/release.keystore"
properties="$dir/release-signing.properties"
if [[ -s "$key" && -s "$properties" ]]; then
    exit 0
fi
if [[ -e "$key" || -e "$properties" ]]; then
    printf 'Incomplete release signing setup. Restore the matching key and properties.\n' >&2
    exit 1
fi
tmp=$(mktemp -d "$dir/.release-key.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
openssl rand -hex 32 > "$tmp/password"
/opt/jdk17/bin/keytool -genkeypair -noprompt -storetype PKCS12 -alias superline-release \
    -keyalg RSA -keysize 3072 -validity 10000 -dname 'CN=Super-Line' \
    -keystore "$tmp/keystore" -storepass:file "$tmp/password"
{
    printf 'storeFile=%s\nkeyAlias=superline-release\n' "$key"
    read -r password < "$tmp/password"
    printf 'storePassword=%s\nkeyPassword=%s\n' "$password" "$password"
} > "$tmp/properties"
mv -- "$tmp/keystore" "$key"
mv -- "$tmp/properties" "$properties"
