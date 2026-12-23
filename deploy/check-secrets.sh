#!/usr/bin/env bash
# Fail when a key of the encrypted document reaches no container.
# Needs Compose 2.31.0 or newer: some older releases lack --variables or cut names at a digit.
#
#   deploy/check-secrets.sh <dev|prod>
#
# Compose drops a variable that no file references, silently. Key names are plaintext in a
# SOPS document, so only names are read and printed here.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
env_name=${1:?usage: check-secrets.sh <dev|prod>}
document="${APEX_SECRETS_DIR:-$root/../apex-secrets}/environments/$env_name/apex.enc.yaml"

# Used by processes run outside compose (make dev-native); compose builds its own.
native_only=""
[ "$env_name" = "dev" ] && native_only="DATABASE_URL"

variables=$("$root/deploy/compose.sh" "$env_name" config --variables | awk 'NR > 1 { print $1 }')
unused=""
while read -r name; do
  [ "$name" = "$native_only" ] && continue
  grep -qx "$name" <<<"$variables" || unused="$unused $name"
done < <(sed -n 's/^\([A-Z][A-Z0-9_]*\):.*/\1/p' "$document")
if [ -n "$unused" ]; then
  echo "check-secrets: no compose file references:$unused" >&2
  exit 1
fi
echo "check-secrets: every $env_name secret is forwarded"
