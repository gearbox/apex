#!/usr/bin/env bash
# Backup and restore, end to end: real PostgreSQL, Redis, age and rclone, and the real API image.
#
#   API_IMAGE=apex-api:ci tests/deploy/backup_restore.sh
#
# Needs Docker, age 1.3+, rclone and python3. Only SOPS, R2 and the heartbeat service are replaced:
# by an environment variable, a directory and a small HTTP server. Refuses to run where Apex runs.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
api_image=${API_IMAGE:?the API image to test with}
postgres_image=${POSTGRES_IMAGE:-postgres:16-alpine}
redis_image=${REDIS_IMAGE:-redis:7-alpine}
backup="$root/deploy/backup.sh"
restore="$root/deploy/restore.sh"

for name in apex-postgres apex-redis apex-api; do
  if docker inspect "$name" >/dev/null 2>&1; then
    echo "a container named $name exists: not a test machine" >&2
    exit 1
  fi
done

work=$(mktemp -d)
listener=""
# shellcheck disable=SC2317,SC2329  # called by the EXIT trap
cleanup() {
  [ -z "$listener" ] || kill "$listener" 2>/dev/null || true
  docker rm -fv apex-api apex-postgres apex-redis apex-restore-test >/dev/null 2>&1 || true
  docker network rm apex-backup-test >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
equal() { [ "$2" = "$3" ] || fail "$1: expected '$3', got '$2'"; }
refused() { # refused <message> <command...>
  local message=$1 output
  shift
  if output=$("$@" 2>&1); then fail "should have failed: $*"; fi
  grep -qF "$message" <<<"$output" || fail "expected '$message', got: $output"
}
sql() { docker exec -i apex-postgres psql -X -qAt -v ON_ERROR_STOP=1 -U apex -d "${1:-apex}"; }
probe() { # the token check of the running release, against the real Redis
  docker run --rm -i --network apex-backup-test -e REDIS_URL=redis://:test@apex-redis:6379/0 \
    -e JWT_SECRET_KEY=backup-restore-test-secret-32-bytes -e PYTHONPATH=/app \
    -v "$root/tests/deploy/token_probe.py:/tmp/token_probe.py:ro" \
    "$api_image" python /tmp/token_probe.py "$@"
}
database_exists() { sql postgres <<<"SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = '$1')"; }
heartbeats() { tr '\n' ' ' <"$work/heartbeats"; : >"$work/heartbeats"; }
files() { find "$work/r2/apex-test-backups" -type f | wc -l | tr -d ' '; }

# --- the host: identities, config and remotes
mkdir -p "$work/secrets/environments/prod" "$work/secrets/recipients" "$work/r2/apex-test-backups"
for name in apex-prod misa-recovery-prod; do
  age-keygen -pq -o "$work/$name.txt" 2>/dev/null
  age-keygen -y "$work/$name.txt" >"$work/secrets/recipients/$name.pub"
done
echo 'BACKUP_R2_BUCKET=apex-test-backups' >"$work/secrets/environments/prod/config.env"
: >"$work/heartbeats"
python3 - "$work" <<'PY' &
import http.server, pathlib, sys

work = pathlib.Path(sys.argv[1])

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with (work / "heartbeats").open("a") as log:
            log.write(self.path + "\n")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass

server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
(work / "port").write_text(str(server.server_port))
server.serve_forever()
PY
listener=$!
until [ -s "$work/port" ]; do sleep 0.1; done
url="http://127.0.0.1:$(cat "$work/port")"
export NO_PROXY=127.0.0.1 no_proxy=127.0.0.1
export APEX_BACKUP_SECRETS=loaded APEX_SECRETS_DIR="$work/secrets" APEX_STATE_DIR="$work/state"
export SOPS_AGE_KEY_FILE="$work/apex-prod.txt"
export BACKUP_HEARTBEAT_URL="$url/backup" RESTORE_TEST_HEARTBEAT_URL="$url/restore"
export REDIS_PASSWORD=test
export RCLONE_CONFIG_BACKUPS_TYPE=alias RCLONE_CONFIG_BACKUPS_REMOTE="$work/r2"

# --- the stack
docker network create apex-backup-test >/dev/null
docker run -d --name apex-postgres --network apex-backup-test \
  -e POSTGRES_USER=apex -e POSTGRES_PASSWORD=test -e POSTGRES_DB=apex \
  -v "$root/scripts/init-db.sql:/docker-entrypoint-initdb.d/init-db.sql:ro" "$postgres_image" >/dev/null
docker run -d --name apex-redis --network apex-backup-test "$redis_image" \
  redis-server --requirepass test >/dev/null
for _ in $(seq 60); do
  if docker exec apex-postgres pg_isready -q -h 127.0.0.1; then break; fi
  sleep 1
done
docker run --rm --network apex-backup-test \
  -e DATABASE_URL=postgresql+asyncpg://apex:test@apex-postgres:5432/apex "$api_image" \
  alembic upgrade head >"$work/alembic.log" 2>&1 || { cat "$work/alembic.log" >&2; exit 1; }
docker run -d --name apex-api --network apex-backup-test --entrypoint sleep "$api_image" 3600 >/dev/null

step "C1 a migrated database that nobody uses is not backed up"
refused "nobody has registered" "$backup"
equal "heartbeats" "$(heartbeats)" "/backup/1 "
equal "files" "$(files)" 0

step "C2 a backup is uploaded, encrypted, and leaves nothing behind"
sql <<'SQL'
INSERT INTO users (id, email, product_id, display_name)
SELECT gen_random_uuid(), 'user' || n || '@example.invalid', 'synthara', 'PLAINTEXT-MARKER ž日'
FROM generate_series(1, 500) n;
INSERT INTO token_accounts (id, account_type, user_id, product_id)
SELECT gen_random_uuid(), 'personal', id, 'synthara' FROM users WHERE role = 'user';
INSERT INTO token_transactions (id, account_id, transaction_type, amount, balance_after, product_id)
SELECT gen_random_uuid(), id, 'signup_bonus', 300, 300, 'synthara' FROM token_accounts;
INSERT INTO refresh_tokens (id, user_id, token_hash, family_id, product_id, expires_at)
SELECT gen_random_uuid(), id, md5(id::text), gen_random_uuid(), 'synthara', now() + interval '7 days'
FROM users WHERE role = 'user';
INSERT INTO push_subscriptions (id, user_id, product_id, endpoint, p256dh, auth)
SELECT gen_random_uuid(), id, 'synthara', 'https://push.invalid/' || id, 'k', 'a'
FROM users WHERE role = 'user';
INSERT INTO mcp_oauth_clients (id, product_id, client_id, redirect_uris)
VALUES (gen_random_uuid(), 'synthara', 'test', '{https://client.invalid}');
INSERT INTO mcp_oauth_grants (id, product_id, user_id, client_pk, scope, resource, refresh_expires_at)
SELECT gen_random_uuid(), 'synthara', u.id, c.id, 'studio:read', 'https://api.invalid', now() + interval '9 days'
FROM users u, mcp_oauth_clients c WHERE u.role = 'user';
INSERT INTO mcp_oauth_tokens (id, product_id, grant_id, kind, token_hash, expires_at)
SELECT gen_random_uuid(), 'synthara', id, 'refresh', md5(id::text) || md5(id::text), now() + interval '9 days'
FROM mcp_oauth_grants;
SQL
"$backup"
equal "heartbeats" "$(heartbeats)" "/backup/0 "
newest=$("$restore" list | tail -n 1 | cut -d ' ' -f 1)
equal "left behind" "$(find "$work/state" -mindepth 1 ! -name '*.lock' | wc -l | tr -d ' ')" 0
if grep -rqa "PLAINTEXT-MARKER" "$work/r2"; then fail "the upload is readable"; fi

step "C3 each key reads it alone"
for name in apex-prod misa-recovery-prod; do
  rows=$(age -d -i "$work/$name.txt" "$work/r2/apex-test-backups/$newest" |
    docker exec -i apex-postgres pg_restore -a -t users -f - | grep -c PLAINTEXT-MARKER)
  equal "rows read with $name" "$rows" 500
done

step "C4 the restore test passes on a good backup, and cleans up"
"$restore" test
equal "heartbeats" "$(heartbeats)" "/restore/0 "
if docker inspect apex-restore-test >/dev/null 2>&1; then fail "the test container is still there"; fi

step "C5 the restore test fails on a damaged backup"
cp "$work/r2/apex-test-backups/$newest" "$work/good"
size=$(stat -c %s "$work/good")
printf 'damaged!' | dd of="$work/r2/apex-test-backups/$newest" bs=1 seek=$((size - 1000)) conv=notrunc 2>/dev/null
refused "failed to decrypt and authenticate" "$restore" test
equal "heartbeats" "$(heartbeats)" "/restore/1 "
cp "$work/good" "$work/r2/apex-test-backups/$newest"

step "C6 the restore test fails when the newest backup is old"
mv "$work/r2/apex-test-backups/$newest" "$work/r2/apex-test-backups/apex-20200101T000000Z.dump.age"
refused "is older than 3 hours" "$restore" test
refused "is older than 14 days" "$restore" load apex-20200101T000000Z.dump.age
mv "$work/r2/apex-test-backups/apex-20200101T000000Z.dump.age" "$work/r2/apex-test-backups/$newest"
heartbeats >/dev/null

step "C7 loading a backup changes nothing live"
sql <<<"UPDATE users SET display_name = 'LOST' WHERE role = 'user'"
"$restore" load "$newest"
equal "live rows" "$(sql <<<"SELECT count(*) FROM users WHERE display_name = 'LOST'")" 500
refused "already exists" "$restore" load "$newest"

step "C17 a load that fails leaves nothing to switch to"
sql postgres <<<"DROP DATABASE apex_restored"
printf 'damaged!' | dd of="$work/r2/apex-test-backups/$newest" bs=1 seek=$((size - 1000)) conv=notrunc 2>/dev/null
refused "failed to decrypt and authenticate" "$restore" load "$newest"
equal "restored database exists" "$(database_exists apex_restored)" f
equal "partial database exists" "$(database_exists apex_loading)" f
cp "$work/good" "$work/r2/apex-test-backups/$newest"
"$restore" load "$newest"

step "C8 the switch is all or nothing, then live"
sql <<<"INSERT INTO users (id, email, product_id) VALUES (gen_random_uuid(), 'late@example.invalid', 'synthara')"
# Somebody from the backup, and somebody who registered after it.
mapfile -t people < <(sql <<<"(SELECT id FROM users WHERE email = 'user1@example.invalid')
  UNION ALL (SELECT id FROM users WHERE email = 'late@example.invalid')")
probe mint "${people[@]}" >"$work/tokens"
equal "tokens accepted before the switch" "$(probe check <"$work/tokens")" 4
docker stop -t 0 apex-redis >/dev/null
refused "cannot revoke the access tokens" "$restore" switch
equal "databases without Redis" "$(database_exists apex)$(database_exists apex_restored)" tt
docker start apex-redis >/dev/null
docker start apex-api >/dev/null
docker stop -t 0 apex-api >/dev/null
docker exec apex-postgres psql -U apex -d apex -c 'SELECT pg_sleep(12)' >/dev/null &
sleep 1
refused "is being accessed by other users" "$restore" switch
equal "databases" "$(sql postgres <<<"SELECT count(*) FROM pg_database WHERE datname IN ('apex', 'apex_restored')")" 2
wait $! || true
docker start apex-api >/dev/null
"$restore" switch
equal "API running" "$(docker inspect --format '{{.State.Running}}' apex-api)" false
equal "restored rows" "$(sql <<<"SELECT count(*) FROM users WHERE display_name LIKE 'PLAINTEXT-MARKER%'")" 500
equal "ledger" "$(sql <<<"SELECT sum(amount) FROM token_transactions")" 150000
for table in refresh_tokens mcp_oauth_tokens mcp_oauth_grants push_subscriptions; do
  equal "rows in $table" "$(sql <<<"SELECT count(*) FROM $table")" 0
done
equal "old access tokens and content cookies accepted" "$(probe check <"$work/tokens")" 0
sleep 1
equal "new tokens accepted" "$(probe mint "${people[0]}" | probe check)" 2
equal "old database kept" "$(sql postgres <<<"SELECT count(*) FROM pg_database WHERE datname LIKE 'apex_before_%'")" 1
refused "token_transactions rows are immutable" docker exec apex-postgres \
  psql -v ON_ERROR_STOP=1 -U apex -d apex -c 'UPDATE token_transactions SET amount = 1'

step "C9 a script that is killed never reports success"
exec 7>"$work/state/backup.lock"
flock 7
"$backup" >/dev/null 2>&1 7>&- &
stopped=$!
sleep 2
kill -TERM "$stopped"
wait "$stopped" || true
exec 7>&-
equal "heartbeats" "$(heartbeats)" "/backup/1 "

step "C10 a database that lost most of its data raises the alarm, after the upload"
sleep 1
before=$(files)
sql postgres <<<"DROP DATABASE apex WITH (FORCE)"
sql postgres <<<"CREATE DATABASE apex"
sql <<<"CREATE TABLE users (role text); INSERT INTO users VALUES ('user'); CREATE TABLE alembic_version (v text)"
refused "less than half the size" "$backup"
equal "files" "$(files)" $((before + 1))
equal "heartbeats" "$(heartbeats)" "/backup/1 "

printf '\nall backup and restore contracts hold\n'
