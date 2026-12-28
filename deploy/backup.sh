#!/usr/bin/env bash
# Back up the production database: dump, encrypt, prove it is readable, upload to R2.
#
#   sudo /opt/apex/deploy/backup.sh
#
# Run hourly by apex-backup.timer, and by deploy.sh before migrations. No plaintext reaches the
# disk. R2 deletes old backups (a lifecycle rule); this script never deletes one.
set -euo pipefail

log() { printf '%s backup: %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

workdir=""
finished=no
# shellcheck disable=SC2317,SC2329  # called by the EXIT trap; the code depends on the version
finish() {
  local status=$?
  # When a signal ends the script, $? can be 0. systemd ends it that way after a timeout.
  [ "$finished" = yes ] || [ "$status" -ne 0 ] || status=1
  [ -z "$workdir" ] || rm -rf "$workdir"
  report "$BACKUP_HEARTBEAT_URL" "$status"
}

main() {
  root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  # shellcheck source=deploy/backup-lib.sh
  . "$root/deploy/backup-lib.sh"
  require_secrets "$root/deploy/backup.sh" "$@"
  : "${BACKUP_HEARTBEAT_URL:?not in the secrets document}"
  trap finish EXIT

  local state_dir=${APEX_STATE_DIR:-/var/lib/apex} recipients="$APEX_SECRETS_DIR/recipients"
  local name in_use previous size tables
  use_backup_bucket
  umask 077
  mkdir -p "$state_dir"
  exec 8>"$state_dir/backup.lock"
  flock -w 900 8 || die "another backup, a deploy or a restore holds the lock"

  # An empty database means a lost volume. Its backup would look like the newest good one.
  in_use=$(database_in_use)
  [ "$in_use" = t ] || die "nobody has registered in this database: refusing to back it up"

  workdir=$(mktemp -d "$state_dir/backup.XXXXXX")
  name="apex-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
  # Two keys can read a backup: this host's, for the restore test, and the offline recovery key.
  # shellcheck disable=SC2016  # expanded inside the container
  docker exec "$DB_CONTAINER" \
    sh -c 'exec pg_dump -Fc --lock-wait-timeout=60s -U "$POSTGRES_USER" -d "$POSTGRES_DB"' |
    age -R "$recipients/apex-prod.pub" -R "$recipients/misa-recovery-prod.pub" -o "$workdir/$name"

  # Decrypt and read all of it back, so that a broken file is never uploaded.
  tables=$(age -d -i "$SOPS_AGE_KEY_FILE" "$workdir/$name" |
    docker exec -i "$DB_CONTAINER" pg_restore -f - |
    { grep -cE '^COPY public\.(users|alembic_version) ' || true; })
  [ "$tables" = 2 ] || die "the new dump cannot be read back"

  previous=$(list_backups | tail -n 1)
  size=$(stat -c %s "$workdir/$name")
  rclone copyto "$workdir/$name" "$bucket/$name"
  log "uploaded $name ($size bytes)"

  # Uploaded first, because it is evidence. Then the alarm.
  if [ -n "$previous" ] && [ "$size" -lt $((${previous##* } / 2)) ]; then
    die "$name is less than half the size of ${previous% *}: check the database for lost data"
  fi
  finished=yes
}

main "$@"
exit
