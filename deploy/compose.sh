#!/usr/bin/env bash
# docker compose for one environment: the right files, config and secrets.
#
#   deploy/compose.sh <dev|prod> <compose args...>
#
# Every compose command needs this, `logs` and `ps` included: compose interpolates the
# whole file first and stops at the first missing ${VAR:?}.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
env_name=${1:?usage: compose.sh <dev|prod> <compose args...>}
shift

compose=(docker compose --project-directory "$root" -f "$root/docker-compose.yml")
case "$env_name" in
  dev)
    # Non-secret dev config stays in ./.env, which compose loads by default.
    compose+=(-f "$root/docker-compose.dev.yml")
    ;;
  prod)
    # Exported: the overlay mounts the published legal documents from this checkout.
    export APEX_SECRETS_DIR="${APEX_SECRETS_DIR:-$root/../apex-secrets}"
    config="$APEX_SECRETS_DIR/environments/prod/config.env"
    [ -f "$config" ] || { echo "compose: no config at $config" >&2; exit 1; }
    # A fixed project name: volumes must not depend on the checkout's directory name.
    compose+=(--project-name apex-prod --env-file "$config" -f "$root/docker-compose.prod.yml")
    ;;
  *)
    echo "compose: unknown environment: $env_name" >&2
    exit 1
    ;;
esac

exec "$root/deploy/with-secrets.sh" "$env_name" "${compose[@]}" "$@"
