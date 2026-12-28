#!/usr/bin/env bash
# Deploy one commit of apex to this host (production). Run as root on the VPS.
#
#   sudo /opt/apex/deploy/deploy.sh <commit-sha on master>
#
# Rolling back is deploying the previous SHA from releases.log. Migrations are not
# downgraded. All of it is inside main() so bash has parsed the whole file before the
# checkout below replaces it.
set -euo pipefail

log() { printf '%s deploy: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

main() {
  local requested=${1:?usage: deploy.sh <commit-sha>}
  local root secrets_dir state_dir sha secrets_rev deployed in_use
  root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  secrets_dir=${APEX_SECRETS_DIR:-$root/../apex-secrets}
  state_dir=${APEX_STATE_DIR:-/var/lib/apex}
  export APEX_SECRETS_DIR=$secrets_dir
  export SOPS_AGE_KEY_FILE=${SOPS_AGE_KEY_FILE:-/etc/apex/age/prod.txt}

  mkdir -p "$state_dir"
  exec 9>"$state_dir/deploy.lock"
  flock -n 9 || die "another deploy is running"

  git -C "$secrets_dir" pull --ff-only --quiet
  secrets_rev=$(git -C "$secrets_dir" rev-parse --short HEAD)

  git -C "$root" fetch --quiet origin master
  sha=$(git -C "$root" rev-parse --verify --quiet "$requested^{commit}") || die "unknown commit $requested"
  git -C "$root" merge-base --is-ancestor "$sha" origin/master || die "$sha is not on master"
  git -C "$root" checkout --quiet --detach "$sha"

  # CI tags images with the first 7 characters of the commit (metadata-action, format=short).
  export API_IMAGE="ghcr.io/gearbox/apex-api:sha-${sha:0:7}"
  local compose=("$root/deploy/compose.sh" prod)

  log "checking configuration (apex ${sha:0:7}, secrets $secrets_rev)"
  "${compose[@]}" config --quiet
  "$root/deploy/check-secrets.sh" prod
  "${compose[@]}" pull --quiet
  # Settings, legal documents, LLM registry: fail here, while the old release still runs.
  "${compose[@]}" run --rm --no-deps -T api python -m src.cli.preflight || die "preflight failed"

  if "${compose[@]}" config --services | grep -x audio-analyzer >/dev/null; then
    "${compose[@]}" run --rm --no-deps -T audio-analyzer \
      python -m src.workers.audio_analysis --check || die "analyzer check failed"
  fi

  "${compose[@]}" up -d --wait postgres redis
  # shellcheck source=deploy/backup-lib.sh
  . "$root/deploy/backup-lib.sh"
  in_use=$(database_in_use) || die "cannot tell whether the database is in use"
  if [ "$in_use" = t ]; then
    log "backing up"
    "$root/deploy/backup.sh" || die "backup failed: nothing was migrated"
  else
    log "no backup: nobody has registered in this database"
  fi
  # Until the deploy ends: a dump holds locks that a migration would wait for.
  exec 8>"$state_dir/backup.lock"
  flock -w 900 8 || die "a backup is still running"

  log "migrating"
  "${compose[@]}" run --rm migrations

  log "starting"
  "${compose[@]}" up -d --wait --remove-orphans

  deployed=$("${compose[@]}" exec -T api curl -sf http://localhost:8000/health/ready |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["build_sha"])') || die "readiness check failed"
  [ "$deployed" = "$sha" ] || die "running build is '$deployed', expected $sha"

  printf '%s apex=%s secrets=%s\n' "$(date -u +%FT%TZ)" "$sha" "$secrets_rev" >>"$state_dir/releases.log"
  log "done: ${sha:0:7}"
}

main "$@"
exit
