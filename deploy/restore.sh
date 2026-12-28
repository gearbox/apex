#!/usr/bin/env bash
# Restore the production database from a backup, or prove that it would work.
#
#   sudo /opt/apex/deploy/restore.sh list            every backup with its size
#   sudo /opt/apex/deploy/restore.sh test            newest backup into a throwaway container
#   sudo /opt/apex/deploy/restore.sh load <name>     into the new database apex_restored
#   sudo /opt/apex/deploy/restore.sh switch          make apex_restored the live database
#
# `load` changes nothing that is live. `switch` keeps the old database under another name.
set -euo pipefail

log() { printf '%s restore: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

RESTORED=apex_restored
TEST_CONTAINER=apex-restore-test
workdir=""
heartbeat=""
finished=no
# shellcheck disable=SC2329  # called by the EXIT trap
finish() {
  local status=$?
  # When a signal ends the script, $? can be 0. systemd ends it that way after a timeout.
  [ "$finished" = yes ] || [ "$status" -ne 0 ] || status=1
  [ -z "$workdir" ] || rm -rf "$workdir"
  if [ -n "$heartbeat" ]; then
    docker rm -fv "$TEST_CONTAINER" >/dev/null 2>&1 || true
    report "$heartbeat" "$status"
  fi
}

# Seconds since the backup <name> was taken.
age_of() {
  [[ $1 =~ ^apex-([0-9]{8})T([0-9]{2})([0-9]{2})([0-9]{2})Z\.dump\.age$ ]] || die "not a backup name: $1"
  local taken
  taken=$(date -u -d "${BASH_REMATCH[1]} ${BASH_REMATCH[2]}:${BASH_REMATCH[3]}:${BASH_REMATCH[4]}" +%s)
  echo $(($(date +%s) - taken))
}

# restore_into <name> <container> <database>
restore_into() {
  workdir=$(mktemp -d "$state_dir/restore.XXXXXX")
  rclone copyto "$bucket/$1" "$workdir/$1"
  # shellcheck disable=SC2016  # expanded inside the container
  age -d -i "$SOPS_AGE_KEY_FILE" "$workdir/$1" |
    docker exec -i "$2" sh -c \
      'exec pg_restore --exit-on-error --no-owner --no-privileges -U "$POSTGRES_USER" -d "$1"' sh "$3"
  local problems
  problems=$(psql_in "$2" "$3" <<'SQL'
SELECT 'no single alembic revision' WHERE (SELECT count(*) FROM public.alembic_version) <> 1
UNION ALL SELECT 'no users' WHERE NOT EXISTS (SELECT 1 FROM public.users WHERE role <> 'system')
UNION ALL SELECT 'invalid index ' || indexrelid::regclass FROM pg_index WHERE NOT indisvalid
UNION ALL SELECT 'unchecked constraint ' || conname FROM pg_constraint WHERE NOT convalidated;
SQL
)
  [ -z "$problems" ] || die "$1 was restored but is not usable: $problems"
}

test_newest() {
  : "${RESTORE_TEST_HEARTBEAT_URL:?not in the secrets document}"
  heartbeat=$RESTORE_TEST_HEARTBEAT_URL
  local name age postgres_image api_image url
  name=$(list_backups | tail -n 1)
  name=${name% *}
  [ -n "$name" ] || die "the bucket has no backup"
  age=$(age_of "$name")
  [ "$age" -le 10800 ] || die "the newest backup, $name, is older than 3 hours"

  # The images that run right now, so the test covers what a real restore would use.
  postgres_image=$(docker inspect --format '{{.Image}}' "$DB_CONTAINER")
  api_image=$(docker inspect --format '{{.Image}}' apex-api)
  docker rm -fv "$TEST_CONTAINER" >/dev/null 2>&1 || true
  docker run -d --name "$TEST_CONTAINER" --network none --memory 1g \
    -e POSTGRES_USER=apex -e POSTGRES_DB=apex -e POSTGRES_HOST_AUTH_METHOD=trust \
    "$postgres_image" >/dev/null
  # Over TCP: while it initializes, the image runs a temporary server on the socket only.
  local tries=0
  until docker exec "$TEST_CONTAINER" pg_isready -q -h 127.0.0.1; do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || die "the throwaway PostgreSQL did not start"
    sleep 1
  done
  psql_in "$TEST_CONTAINER" postgres <<<"CREATE DATABASE $RESTORED TEMPLATE template0"
  restore_into "$name" "$TEST_CONTAINER" "$RESTORED"

  # The running release must be able to use it. Before a deploy's migrations it may be behind.
  url="postgresql+asyncpg://apex@127.0.0.1:5432/$RESTORED"
  docker run --rm --network "container:$TEST_CONTAINER" -e DATABASE_URL="$url" "$api_image" \
    sh -c 'alembic upgrade head && alembic check' >"$workdir/alembic.log" 2>&1 ||
    { tail -n 20 "$workdir/alembic.log" >&2; die "the running release cannot use $name"; }
  log "$name restores: $(psql_in "$TEST_CONTAINER" "$RESTORED" <<<"SELECT count(*) || ' accounts' FROM public.users WHERE role <> 'system'")"
}

load() {
  local name=${1:?usage: restore.sh load <name> (see restore.sh list)} age exists
  age=$(age_of "$name")
  # Accounts erased since then come back. Up to 14 days, the erasure worker finds them again.
  [ "$age" -le $((14 * 86400)) ] || [ "${APEX_RESTORE_OLD:-}" = yes ] ||
    die "$name is older than 14 days and would bring back erased accounts: read 'Restore' in the production guide"
  exists=$(psql_in "$DB_CONTAINER" postgres <<<"SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = '$RESTORED')")
  [ "$exists" = f ] || die "$RESTORED already exists: drop it first"
  psql_in "$DB_CONTAINER" postgres <<<"CREATE DATABASE $RESTORED TEMPLATE template0"
  restore_into "$name" "$DB_CONTAINER" "$RESTORED"
  log "$name is in $RESTORED. Nothing live has changed. Next: restore.sh switch"
}

switch() {
  local live old container
  exec 9>"$state_dir/deploy.lock"
  flock -n 9 || die "a deploy is running"
  exec 8>"$state_dir/backup.lock"
  flock -w 900 8 || die "a backup is running"
  live=$(live_database)
  old="${live}_before_$(date -u +%Y%m%dT%H%M%SZ | tr '[:upper:]' '[:lower:]')"

  # Sessions and links that were ended after the backup must not come back to life.
  psql_in "$DB_CONTAINER" "$RESTORED" <"$root/deploy/after-restore.sql"
  for container in apex-api apex-audio-analyzer; do
    if docker inspect "$container" >/dev/null 2>&1; then docker stop "$container" >/dev/null; fi
  done
  psql_in "$DB_CONTAINER" postgres <<SQL
BEGIN;
ALTER DATABASE "$live" RENAME TO "$old";
ALTER DATABASE "$RESTORED" RENAME TO "$live";
COMMIT;
SQL
  log "switched. The old database is $old. The API is stopped: run deploy.sh <sha> to start it"
}

main() {
  root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  # shellcheck source=deploy/backup-lib.sh
  . "$root/deploy/backup-lib.sh"
  local command=${1:?usage: restore.sh list | test | load <name> | switch}
  require_secrets "$root/deploy/restore.sh" "$@"
  shift
  state_dir=${APEX_STATE_DIR:-/var/lib/apex}
  umask 077
  mkdir -p "$state_dir"
  use_backup_bucket
  trap finish EXIT
  case "$command" in
    list) list_backups ;;
    test) test_newest ;;
    load) load "$@" ;;
    switch) switch ;;
    *) die "unknown command: $command" ;;
  esac
  finished=yes
}

main "$@"
exit
