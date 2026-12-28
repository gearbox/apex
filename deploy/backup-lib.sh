# shellcheck shell=bash
# Shared by backup.sh, restore.sh and deploy.sh. Sourced, never run. Linux only.
# The caller sets `root` and defines `log` and `die`.

DB_CONTAINER=apex-postgres

# Re-run the calling script with the production secrets in its environment.
#   require_secrets "$0" "$@"
require_secrets() {
  export APEX_SECRETS_DIR=${APEX_SECRETS_DIR:-$root/../apex-secrets}
  export SOPS_AGE_KEY_FILE=${SOPS_AGE_KEY_FILE:-/etc/apex/age/prod.txt}
  if [ "${APEX_BACKUP_SECRETS:-}" != loaded ]; then
    export APEX_BACKUP_SECRETS=loaded
    exec "$root/deploy/with-secrets.sh" prod "$@"
  fi
}

# One non-empty value of the production config.env. It is a compose file, so it is never sourced.
config_value() {
  local value
  value=$(sed -n "s/^$1=//p" "$APEX_SECRETS_DIR/environments/prod/config.env")
  [ -n "$value" ] || die "$1 is not set in config.env"
  printf '%s' "$value"
}

# Point the rclone remote `backups:` at the bucket. Credentials stay in the environment.
# Tests define the remote themselves.
use_backup_bucket() {
  local account
  bucket=$(config_value BACKUP_R2_BUCKET)
  bucket="backups:$bucket"
  export RCLONE_CONFIG=/dev/null
  [ -z "${RCLONE_CONFIG_BACKUPS_TYPE:-}" ] || return 0
  account=$(config_value R2_ACCOUNT_ID)
  export RCLONE_CONFIG_BACKUPS_TYPE=s3
  export RCLONE_CONFIG_BACKUPS_PROVIDER=Cloudflare
  export RCLONE_CONFIG_BACKUPS_REGION=auto
  export RCLONE_CONFIG_BACKUPS_ENDPOINT="https://$account.r2.cloudflarestorage.com"
  # The token may only touch objects, so rclone must not try to create the bucket.
  export RCLONE_CONFIG_BACKUPS_NO_CHECK_BUCKET=true
  export RCLONE_CONFIG_BACKUPS_ACCESS_KEY_ID=${BACKUP_R2_ACCESS_KEY_ID:?not in the secrets document}
  export RCLONE_CONFIG_BACKUPS_SECRET_ACCESS_KEY=${BACKUP_R2_SECRET_ACCESS_KEY:?not in the secrets document}
}

# "<name> <bytes>" per backup, oldest first: the UTC time in the name sorts.
list_backups() {
  rclone lsf --files-only --include 'apex-*.dump.age' --format ps --separator ' ' "$bucket" | sort
}

# Run SQL from stdin. psql_in <container> <database>
psql_in() {
  # shellcheck disable=SC2016  # expanded inside the container
  docker exec -i "$1" sh -c 'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1"' sh "$2"
}

live_database() { docker exec "$DB_CONTAINER" printenv POSTGRES_DB; }

# Prints t once somebody has registered. A new or lost volume prints f; an error is an error.
# Migration 002 creates the system user, so an "empty" database always has that one.
SOMEBODY_REGISTERED="SELECT EXISTS (SELECT 1 FROM public.users WHERE role <> 'system')"
database_in_use() {
  local name exists
  # `set -e` is off inside $(...), and an error must never read as "not in use".
  name=$(live_database) || return 1
  exists=$(psql_in "$DB_CONTAINER" "$name" <<<"SELECT to_regclass('public.users') IS NOT NULL") || return 1
  if [ "$exists" = t ]; then
    psql_in "$DB_CONTAINER" "$name" <<<"$SOMEBODY_REGISTERED"
  else
    echo f
  fi
}

# Tell the dead man's switch how it went. Its silence is the alarm when the host is gone.
report() {
  curl -fsS -m 10 --retry 3 -o /dev/null "$1/$2" || log "WARNING: heartbeat not delivered"
}
