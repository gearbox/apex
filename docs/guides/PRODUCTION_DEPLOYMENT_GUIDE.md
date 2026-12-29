# Production deployment guide

This guide deploys Apex on an OVH VPS-2 running Debian 13 (trixie) on x86_64. The host decrypts
the private `gearbox/apex-secrets` repository with SOPS and age. GitHub Actions never receives
the age identity or SSH access to the VPS. Apex is reachable through a Cloudflare Tunnel; Docker
publishes no host ports.

## 1. Prepare the host

Create a sudo user and install its SSH public key before disabling password SSH authentication.
Disable password and root SSH login after confirming key authentication for the sudo user. Keep
an existing SSH session open while changing the firewall.

```bash
sudo apt update
sudo apt install -y sudo git curl ca-certificates ufw unattended-upgrades systemd-timesyncd \
  util-linux python3 rclone
sudo ufw allow OpenSSH
sudo ufw enable
sudo ufw status verbose
sudo systemctl enable --now systemd-timesyncd
timedatectl status
```

Confirm `System clock synchronized: yes`; token revocation relies on a synchronized host clock.
Allow inbound SSH only. Do not install a separate nftables ruleset: Docker does not support
custom nftables firewall rules on its host, and its port publishing can bypass ufw's normal
filtering. The production stack therefore exposes no ports.

Remove any conflicting Docker packages before installing Docker Engine:

```bash
for package in docker.io docker-compose podman-docker containerd runc; do
  if dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null | grep -qx installed; then
    sudo apt remove -y "$package"
  fi
done
```

Install Docker Engine from Docker's official Debian repository, using suite `trixie` (not
Debian's `docker.io` package and not Docker's Ubuntu repository):

```bash
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian trixie stable" |
  sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
docker compose version
```

Use Docker Compose 2.31.0 or newer. The production overlay uses the `!reset` tag, and
`deploy/check-secrets.sh` uses `config --variables`, which some releases before 2.31.0 lack or get
wrong for names that contain a digit.

## 2. Install SOPS and age

Install the pinned upstream releases rather than Debian's older age package. Debian 13's packaged
age is too old to create the post-quantum recipients used by the repository.

```bash
cd "$(mktemp -d)"
curl -fsSLO https://github.com/getsops/sops/releases/download/v3.13.3/sops-v3.13.3.linux.amd64
curl -fsSLO https://github.com/FiloSottile/age/releases/download/v1.3.2/age-v1.3.2-linux-amd64.tar.gz
sha256sum -c <<'SUMS'
e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b  sops-v3.13.3.linux.amd64
cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10  age-v1.3.2-linux-amd64.tar.gz
SUMS
sudo install -m 0755 sops-v3.13.3.linux.amd64 /usr/local/bin/sops
tar xzf age-v1.3.2-linux-amd64.tar.gz
sudo install -m 0755 age/age age/age-keygen /usr/local/bin/
sops --version && age --version
```

The SOPS checksum is from the project's published checksum list. The age checksum pins the
release archive used for this setup.

## 3. Create age identities and recipient rules

Create the production identity on the VPS. Keep the private key on this host, readable only by
root; copy only the printed public recipient to the administrator.

```bash
sudo install -d -m 0700 /etc/apex/age
sudo sh -c 'umask 077; age-keygen -pq -o /etc/apex/age/prod.txt'
sudo age-keygen -y /etc/apex/age/prod.txt
```

Before adding production secrets, create a recovery identity on the Mac and move its private key
to offline storage. Add its public recipient to the development rule, run
`sops updatekeys environments/dev/apex.enc.yaml`, then prove the offline identity can decrypt the
updated development document without printing it. Remove and relock the recovery identity after
the check. Losing the administrator and recovery identities would make every encrypted revision
unrecoverable.

Commit the administrator and development recovery public recipients, the updated dev rule and
rewrapped dev document. Once the production host
and recovery recipients exist, add the production rule with administrator, host and recovery
recipients. Do not commit placeholder recipients.

## 4. Add production credentials and config

Use the administrator identity to edit `environments/prod/apex.enc.yaml`. Generate distinct
production credentials; do not copy credentials from development or staging.

| Always required | Add when the feature is enabled |
|---|---|
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `JWT_SECRET_KEY`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `VAPID_PRIVATE_KEY`, `CLOUDFLARE_TUNNEL_TOKEN` | `XAI_API_KEY`, `MODEL_STUDIO_API_KEY`, `RESEND_API_KEY`, `TELEGRAM_BOT_TOKEN` (a different bot from staging), `SUNO_CLIENT_SECRET`, `EXTERNAL_TOKEN_KEYS`, `GOOGLE_OAUTH_CLIENT_SECRET_*`, `VASTAI_API_KEY`, `AISHA_CF_API_TOKEN`, `GITHUB_APP_PRIVATE_KEY_B64`, `HF_TOKEN`, `CIVITAI_API_TOKEN`, `NOWPAYMENTS_*_VEX` |

`TELEGRAM_BOT_TOKEN` alone sends no alerts: an admin must also link a chat and choose them. Follow
[TELEGRAM_OPS_SETUP_GUIDE.md](TELEGRAM_OPS_SETUP_GUIDE.md) after the first deploy.

Generate the database passwords with `openssl rand -hex 32`. These values are embedded in
connection URLs, so do not use `@`, `/`, `#` or `%` in them.

Create `environments/prod/config.env` for non-secret settings. `SERVED_PRODUCTS` (a JSON array)
and `DEFAULT_PRODUCT` are required: a product that is not listed does not exist on this host. Leave
out the settings of products and features that are not served. It must include the production
R2 account and private bucket, public asset bucket and URLs, product app/API URLs, Google OAuth
client IDs, email sender and support addresses, VAPID public key and subject, LLM/Studio/Suno/MCP
settings, external token active key, Model Studio base URL, and GPU session IDs/domains and pinned
provisioning script ref when GPU sessions are enabled. Keep placeholders out of the committed
file; the secrets-repository validator rejects `CHANGE_ME` and secret-looking keys there.
`EMAIL_FROM_ADDRESS` and `SUPPORT_EMAIL` must use real product addresses, never the Compose
`@apex.ai` defaults.

Backups need `BACKUP_R2_BUCKET` in `config.env`, and four values in the encrypted document:
`BACKUP_R2_ACCESS_KEY_ID`, `BACKUP_R2_SECRET_ACCESS_KEY`, `BACKUP_HEARTBEAT_URL` and
`RESTORE_TEST_HEARTBEAT_URL`. Section 10 says where they come from. No container receives them.

### Publish the legal documents

Production serves the copies in `legal/published/` of the secrets repository, which the Compose
overlay mounts read-only. This keeps the operator's name and address out of the public repository.
Fill in `legal/operator.toml` once, then publish from an Apex checkout of the commit to deploy:

```bash
uv run --script tools/publish_legal.py ../apex/legal
git add legal && git commit
```

Repeat this before deploying a release with a new document version; preflight names a version that
is not published. The tool never changes a published version. When the operator's details change,
publish a new dated version in Apex first, then update `operator.toml` and publish.

## 5. Check out both repositories

Create a root-owned SSH key for a read-only deploy key on the private secrets repository. Add the
printed public key as a deploy key on `gearbox/apex-secrets`:

```bash
sudo install -d -m 0700 /root/.ssh
sudo ssh-keygen -t ed25519 -N '' -C 'apex-prod-secrets' -f /root/.ssh/apex-secrets-deploy
sudo cat /root/.ssh/apex-secrets-deploy.pub
```

Clone the Apex application over HTTPS and the secrets repository over SSH. At the first SSH host
key prompt, compare GitHub's displayed fingerprint with its published host key fingerprint before
accepting it:

```bash
sudo git clone https://github.com/gearbox/apex.git /opt/apex
sudo git clone \
  -c core.sshCommand='ssh -i /root/.ssh/apex-secrets-deploy -o IdentitiesOnly=yes' \
  git@github.com:gearbox/apex-secrets.git /opt/apex-secrets
sudo chmod 0700 /opt/apex-secrets
sudo git -C /opt/apex-secrets pull --ff-only
```

The repository-local `core.sshCommand` setting keeps this SSH identity for later pulls by
`deploy.sh`. The deploy key must have read-only access. Keep `/opt` root-owned and not writable by
untrusted users.

If the GHCR image package is private, authenticate Docker as root with a token limited to
`read:packages`. The deploy script uses the image that CI already built and staging ran; it does
not build on the VPS.

## 6. Configure the Cloudflare Tunnel

Create a dedicated production tunnel and set its API hostname routes to `http://api:8000` from
inside the Compose network. Put its token in the production SOPS document. Do not reuse the
staging tunnel token: both hosts would otherwise receive production traffic. The production
Compose stack publishes no ports, and `TRUSTED_IP_HEADER` is set to `cf-connecting-ip` because
Cloudflare is the only ingress path.

## 7. Deploy, inspect and roll back

Deploy a full commit SHA from `master` after CI and staging have passed:

```bash
sudo /opt/apex/deploy/deploy.sh <commit-sha>
sudo cat /var/lib/apex/releases.log
sudo env SOPS_AGE_KEY_FILE=/etc/apex/age/prod.txt API_IMAGE=unused \
  /opt/apex/deploy/compose.sh prod logs -f api
```

The script checks configuration and secret forwarding, pulls the pinned images, runs preflight,
checks the analyzer when its profile is active, starts the database services, backs up the database
if anybody has registered, runs migrations, starts the stack and checks the reported build SHA.
Deploying the previous SHA in `releases.log` is the rollback procedure. A rollback does not downgrade the schema; if a migration is incompatible
with the previous image, fix forward with a new release, or restore the backup this deploy made
(section 10). `API_IMAGE=unused` is only for read-only
Compose commands such as `logs` and `ps`.

### Studio audio analyzer

The analyzer image uses the API tag with `-analyzer` appended (for example,
`sha-abc1234-analyzer`); it needs no separate image variable. Keep both switches unset while
preparing production. Once the staging smoke and resource measurements are accepted, enable the
service and API routes together in `apex-secrets/environments/prod/config.env`:

```dotenv
COMPOSE_PROFILES=audio-analyzer
AUDIO_ANALYSIS_ENABLED=true
```

`STUDIO_ENABLED=true` and the R2 credentials must already be configured. During deploy, the script
runs `python -m src.workers.audio_analysis --check` in the analyzer image after API preflight and
before migrations. The check loads the selected checkpoint and makes no database, Redis or R2
connections; a failure stops the deploy before migrations.

Follow the analyzer's structured startup and job logs with:

```bash
sudo env SOPS_AGE_KEY_FILE=/etc/apex/age/prod.txt API_IMAGE=unused \
  /opt/apex/deploy/compose.sh prod logs -f audio-analyzer
```

To turn the feature off, remove both `COMPOSE_PROFILES` and `AUDIO_ANALYSIS_ENABLED` from
`config.env`, redeploy, then remove the stopped profile service:

```bash
sudo env SOPS_AGE_KEY_FILE=/etc/apex/age/prod.txt API_IMAGE=unused \
  /opt/apex/deploy/compose.sh prod --profile audio-analyzer rm -sf audio-analyzer
```

## 8. Verify reboot and ingress

Reboot the VPS. Docker's restart policy must restore the stack without a SOPS command. From a
different machine, verify that the host port is closed and the tunnel serves the ready endpoint:

```bash
curl --connect-timeout 3 http://<vps-ip>:8000
curl -fsS https://<api-host>/health/ready
```

The first command must fail to connect. The readiness response must report the SHA that was
deployed.

## 9. Rotate credentials

| Credential | Rotation steps |
|---|---|
| Provider/API key | Create a new key, edit the SOPS document, commit, redeploy the same Apex SHA, then revoke the old key. |
| `POSTGRES_PASSWORD` | Run `ALTER ROLE` first, then edit and redeploy. The Postgres image applies the variable only when initializing an empty data volume. |
| `JWT_SECRET_KEY` | Edit and redeploy. Every existing access token becomes invalid. |
| `EXTERNAL_TOKEN_KEYS` | Add a key and select its id with `EXTERNAL_TOKEN_ACTIVE_KEY`. Keep the old key until no rows use it. |
| Leaked age identity | Remove its recipient, run `sops updatekeys` and `sops rotate -i`, then replace every credential it could decrypt. Old Git revisions remain decryptable with the old identity. |

## 10. Back up and restore the database

| | |
|---|---|
| What | The whole PostgreSQL database, every hour and before every migration |
| Where | A separate private R2 bucket, encrypted for this host's key and the offline recovery key |
| At most lost | About 1 hour of data |
| Kept | 28 days. The privacy policy promises that deleted data leaves backups within 30 days, and R2 can take a day to delete. |
| Alarm | An external dead man's switch, so a dead host is noticed too |
| Not included | Users' files in R2, and Redis (sessions, rate limits, live events) |

### Set up once

1. In the Cloudflare dashboard, create the private bucket `apex-prod-backups`. In its settings, add:
   - a lifecycle rule for the whole bucket: delete objects after **28 days**;
   - a bucket lock rule for the whole bucket: retain objects for **14 days**. Until then nobody can
     delete or overwrite a backup with the host's token. The lock must stay shorter than the lifecycle
     rule, because it wins over it.
2. Create an R2 API token with **Object Read & Write** for this bucket only. Never reuse the
   application's token, and never give the application's token access to this bucket.
3. In Better Stack (betterstack.com), create two heartbeat checks and connect the email alert:
   - `backup`: period 1 hour, grace time 1 hour;
   - `restore-test`: period 1 week, grace time 1 day.
4. Add the bucket name to `config.env`, and the token's two keys and the two ping URLs to the
   encrypted document (section 4). Commit, and pull on the host.
5. Register the first account. A database without one is never backed up: it would hide a lost volume.
6. Run both scripts by hand, then turn on the timers:

```bash
sudo git -C /opt/apex-secrets pull --ff-only
sudo /opt/apex/deploy/backup.sh
sudo /opt/apex/deploy/restore.sh test
sudo install -m 0644 /opt/apex/deploy/systemd/apex-* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now apex-backup.timer apex-restore-test.timer
systemctl list-timers 'apex-*'
```

Repeat the `install` and `daemon-reload` lines when a release changes a file in `deploy/systemd/`.

The weekly test restores the newest backup into a throwaway container without a network, then runs the
migrations and `alembic check` of the running release on it. It can't test the recovery key, which is
offline. **Test that by hand before launch and every 3 months**, on the Mac (`brew install libpq` has
`pg_restore`): download the newest object from the dashboard, then

```bash
age -d -i /Volumes/<offline>/recovery-prod.txt apex-<time>.dump.age | pg_restore -l | tail -n 3
```

### When the alarm rings

```bash
journalctl -u apex-backup.service -n 50 --no-pager
```

| Message | Meaning |
|---|---|
| `nobody has registered in this database` | The database is empty. Suspect a lost or wrong volume. Stop, and look before you restore. |
| `less than half the size` | The backup was uploaded, but much data is gone since the last one. |
| `another backup, a deploy or a restore holds the lock` | Something has hung for 15 minutes. |
| No ping, and nothing in the journal | The host, Docker or the timer is down, or SOPS can't decrypt. |

### Restore

`load` changes nothing live. If it fails, it removes what it had loaded. `switch` stops the API, signs
everyone out and swaps the names of the two databases. The old one stays as `apex_before_<time>`.

Signing out covers refresh tokens, access tokens, the cookie that opens images and audio, connected AI
assistants, push notifications and unused email links. Access tokens and the cookie are ended in Redis,
so `switch` needs Redis and stops if it can't reach it. Nothing is renamed then: start Redis and run
`switch` again.

```bash
sudo /opt/apex/deploy/restore.sh list
sudo /opt/apex/deploy/restore.sh load apex-<time>.dump.age
sudo docker exec -it apex-postgres psql -U apex -d apex_restored    # look at it first
sudo /opt/apex/deploy/restore.sh switch
sudo tail -n 1 /var/lib/apex/releases.log
sudo /opt/apex/deploy/deploy.sh <sha>     # migrates if needed, and starts the API
```

Choose the backup from the list. The newest one may already contain the damage. If the last release
caused it, deploy the SHA before it, or a fixed one: the last one would run the same migration again.

Afterwards:

1. **Closed accounts.** An account closed after the backup is open again. If the old database is still
   readable, list them, and close them again:

   ```bash
   sudo docker exec apex-postgres psql -U apex -d apex_before_<time> -c \
     "SELECT id, closed_at FROM users WHERE closed_at > '<time of the backup>'"
   sudo docker exec apex-postgres psql -U apex -d apex -c \
     "UPDATE users SET is_active = false, closed_at = '<closed_at>' WHERE id = '<id>'"
   ```

2. **Passwords and staff roles.** A change made after the backup is undone: an old password works again,
   and so does a role you took away. Compare the two databases:

   ```bash
   access() { sudo docker exec apex-postgres psql -U apex -d "$1" -Atc \
     "SELECT id, role, md5(password_hash) FROM users UNION ALL
      SELECT user_id, permission, product_id FROM admin_permissions ORDER BY 1, 2, 3"; }
   diff <(access apex_before_<time>) <(access apex)
   ```

   Correct roles with `python -m src.cli.manage_admin`. Ask the users with another password to reset it.
3. **Erased accounts.** The erasure worker erases them again within the hour, because they were closed
   at least 14 days before. That is only true for a backup up to 14 days old, so `load` refuses an older
   one. If you have no other, use `APEX_RESTORE_OLD=yes`. Then every account that exists in the restored
   database and not in the old one was erased: set `is_active = false` and `closed_at` 15 days back for
   each of them **before** you start the API.
4. **GPU sessions.** Compare the Vast.ai console with the admin panel. Destroy an instance that the
   database doesn't know: it costs money.
5. Files that were deleted after the backup are gone, although their rows are back.
6. Drop the old database once all is well, and within 14 days: it holds personal data, and nothing
   erases accounts in it.

   ```bash
   sudo docker exec apex-postgres psql -U apex -d apex -c 'DROP DATABASE "apex_before_<time>"'
   ```

### Restore on a new host

1. Follow sections 1 to 6. Add the new host's key to the production rule and to `recipients/apex-prod.pub`.
2. Run `deploy.sh`. It creates an empty database. **Don't turn on the backup timer yet.**
3. The new host's key can't read the old backups. Use the recovery key for `load`, from memory only:

   ```bash
   sudo install -m 0600 /dev/stdin /run/recovery.txt      # paste the key, then Ctrl+D
   sudo env SOPS_AGE_KEY_FILE=/run/recovery.txt /opt/apex/deploy/restore.sh load apex-<time>.dump.age
   sudo rm /run/recovery.txt
   ```

4. Go on with `switch`, `deploy.sh` and the list above. Then turn on the timers.

## Hold or inspect an account erasure

Accounts are erased 14 days after their owner closes them. To see what is waiting, or to preserve one account for a legal request:

```bash
apex() { sudo env SOPS_AGE_KEY_FILE=/etc/apex/age/prod.txt API_IMAGE=unused \
  /opt/apex/deploy/compose.sh prod exec api python -m src.cli.account_erasure "$@"; }
apex pending
apex hold <user-id> --reason "case number"
apex release <user-id>
```

A hold keeps the rows. Files still expire under the normal retention rules, so copy them first if they must be preserved.

If `account_erasure.failed` names a `LiveGpuSessionError`, a Vast.ai instance may still be running and costing money. The hourly sweep keeps trying to destroy it. If it can't, look for the instance in the Vast.ai console and destroy it there. The next sweep finds it gone, and the erasure goes ahead.

## Operational notes

- Never pass secrets through `docker compose --env-file`; that file is for non-secret production
  config. Never write a decrypted file for debugging.
- Plain `docker compose config` can print credential values. Use `deploy/compose.sh`, and only use
  `config --quiet` or `config --variables` in automation.
- The migration service has a `tools` profile and runs only from the deploy script. Do not start
  it as part of a general `up`.
- The secrets repository uses 64-character SHA-256 Git object IDs. Do not assume its commit IDs
  are 40 characters.
- Do not weaken the legal-document check or run production as `ENVIRONMENT=staging`. Legal
  placeholders currently prevent production preflight; resolving the current and historical
  documents is a separate product/legal decision.
- Don't deploy a commit older than the one that added `deploy/backup.sh`. The timers run the scripts of
  the checked-out commit, so the backups would stop.
