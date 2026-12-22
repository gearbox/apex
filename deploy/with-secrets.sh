#!/usr/bin/env bash
# Run a command with one environment's decrypted secrets in its process environment.
#
#   deploy/with-secrets.sh <dev|prod> <command> [args...]
#
# APEX_SECRETS_DIR  checkout of gearbox/apex-secrets (default: ../apex-secrets)
# APEX_SECRETS=off  dev only: skip SOPS and use the plain .env (CI, contributors without a key)
#
# Nothing decrypted is written to disk or printed. Works with macOS's bash 3.2.
set -euo pipefail

die() { echo "with-secrets: $*" >&2; exit 1; }

[ "$#" -ge 2 ] || die "usage: with-secrets.sh <dev|prod> <command> [args...]"
env_name=$1
shift
case "$env_name" in dev | prod) ;; *) die "unknown environment: $env_name" ;; esac

if [ "${APEX_SECRETS:-on}" = "off" ]; then
  [ "$env_name" = "dev" ] || die "APEX_SECRETS=off is for dev only"
  exec "$@"
fi

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
document="${APEX_SECRETS_DIR:-$root/../apex-secrets}/environments/$env_name/apex.enc.yaml"
[ -f "$document" ] || die "no secrets document at $document (set APEX_SECRETS_DIR)"
command -v sops >/dev/null || die "sops is not installed"

# sops runs its argument through `sh -c`, so the argv is quoted back into one string. That sh is
# dash on Debian: `printf %q` is not an option, its $'...' form is a bash extension.
squote="'"
escaped_squote="'\\''"
quoted=""
for argument in "$@"; do
  quoted="$quoted '${argument//$squote/$escaped_squote}'"
done
exec sops exec-env --same-process "$document" "exec$quoted"
