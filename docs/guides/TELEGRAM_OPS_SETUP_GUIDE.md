# Telegram Ops Alerts Setup Guide

How to get operational alerts from an Apex deployment as Telegram messages: new users, problem
reports, failed generations, health changes. For the endpoints and the full list of alerts, see
`docs/BACKEND_API_REFERENCE.md` §15c.

Alerts arrive only when all three are done. Each one is easy to miss, because nothing fails without it:

1. The server has a bot token (steps 1 to 3).
2. An admin has linked their Telegram chat (step 4).
3. That admin has chosen alerts (step 5). **Linking alone subscribes you to nothing.**

The app has no screen for this yet, so steps 4 and 5 use the API.

## Step 1: Create a bot

Create **one bot per environment**. Two servers with the same token block each other: Telegram allows
one reader per bot, and answers the other with `409 Conflict`.

1. In Telegram, open [@BotFather](https://t.me/BotFather) and send `/newbot`.
2. Choose a name (`Synthara Ops`) and a username that ends in `bot` (`synthara_ops_bot`).
3. Copy the token. It gives full control of the bot, so treat it as a password.

Don't set a webhook for the bot. The server reads messages with `getUpdates`, which doesn't work while a
webhook is set.

## Step 2: Give the server the token

The variable is `TELEGRAM_BOT_TOKEN`. `REDIS_URL` must be set too, which every Compose environment does.

| Environment | Where |
|---|---|
| Production | `environments/prod/apex.enc.yaml` in `apex-secrets`, see below |
| Staging | Portainer → the stack → Environment variables, then update the stack |
| Development | `make secrets-edit`, then `make dev` |

For production, in the `apex-secrets` checkout on your computer:

```bash
SOPS_AGE_KEY_FILE="$HOME/.config/apex/age/admin.txt" sops edit environments/prod/apex.enc.yaml
uv run --script tools/validate.py
git add environments/prod/apex.enc.yaml && git commit -m "Set the production Telegram bot token" && git push
```

Then deploy on the server. To change only the token, deploy the commit that is already running, which is
the last line of the log:

```bash
sudo tail -n 1 /var/lib/apex/releases.log
sudo /opt/apex/deploy/deploy.sh <commit-sha>
```

## Step 3: Check that it started

```bash
sudo env SOPS_AGE_KEY_FILE=/etc/apex/age/prod.txt API_IMAGE=unused \
  /opt/apex/deploy/compose.sh prod logs api | grep -E 'telegram[._]'
```

| You see | Meaning |
|---|---|
| `telegram.dispatcher.subscribed` and `telegram.link_poller.started` | Ready |
| `telegram.not_configured` | The token didn't reach the container |
| `telegram.getupdates_conflict` | Another server uses this bot, or it has a webhook |

These lines don't prove that the token is valid. Step 4 does.

## Step 4: Link your chat

You need an account on this product with the `admin` or `superadmin` role. To make yourself one, on the
server:

```bash
sudo env SOPS_AGE_KEY_FILE=/etc/apex/age/prod.txt API_IMAGE=unused \
  /opt/apex/deploy/compose.sh prod exec api \
  python -m src.cli.manage_admin grant-superadmin <your email> --product synthara
```

The rest runs on your computer and needs `curl` and `jq`. Use one terminal for steps 4 and 5. The
origin tells the API which product you mean:

```bash
API=https://api.synthara.app
ORIGIN=https://studio.synthara.app
```

**Sign in.** With a password: run the two `read` lines one at a time, and type your email after the first
and your password after the second. The password isn't shown.

```bash
read -r EMAIL
```

```bash
read -rs PASSWORD
```

```bash
TOKEN=$(EMAIL="$EMAIL" PASSWORD="$PASSWORD" jq -n '{email: env.EMAIL, password: env.PASSWORD}' |
  curl -sS --fail-with-body -H "Origin: $ORIGIN" -H 'Content-Type: application/json' \
    --data-binary @- "$API/v1/auth/login" | jq -r .access_token)
unset PASSWORD
```

If you only sign in with Google, take the token from the browser instead. Open the studio, then the
developer tools → Network, choose any request to the API, and copy the `Authorization` request header
without the word `Bearer`:

```bash
read -rs TOKEN
```

The token works for 15 minutes. After a `401`, get a new one.

**Request a link:**

```bash
ops() { curl -sS --fail-with-body -H "Origin: $ORIGIN" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' "$@"; }

ops -X POST "$API/v1/admin/notifications/telegram/link" | jq -r .deep_link
```

Open the `https://t.me/...` address and press **Start**. The address works once, for 15 minutes. Don't
share it: whoever opens it first receives your alerts.

The bot answers "✅ Telegram linked to your Apex admin account." Check it:

```bash
ops "$API/v1/admin/notifications/telegram" | jq
```

`linked` is `true`.

Link a private chat, not a group: the server ignores the form of the command that groups use
(`/start@<bot> ...`).

## Step 5: Choose the alerts

This set suits a launch:

```bash
ops -X PUT "$API/v1/admin/notifications/preferences" --data-binary @- <<'JSON' | jq
{
  "items": [
    {"notification_class": "health.degraded"},
    {"notification_class": "health.restored"},
    {"notification_class": "provider_authentication.failed", "min_interval_seconds": 300},
    {"notification_class": "token_revocation.failed"},
    {"notification_class": "push_subscriptions.cleanup_failed"},
    {"notification_class": "video_task.orphaned"},
    {"notification_class": "video_task.receipt_unrecorded"},
    {"notification_class": "generation.failed", "min_interval_seconds": 300},
    {"notification_class": "signup_bonus.held"},
    {"notification_class": "feedback.submitted"},
    {"notification_class": "gpu_node.started"},
    {"notification_class": "user.registered"}
  ]
}
JSON
```

- **Every `PUT` replaces the whole list.** An alert that you leave out is turned off.
- `min_interval_seconds` is the shortest time between two messages of one class. Messages in between are
  dropped, and the next one says how many: `(+4 suppressed)`. Don't set it for the health classes: a
  message about a second subsystem would be dropped too.
- `generation.created` is left out, because it sends a message for every generation. Once sign-ups are
  frequent, give `user.registered` an interval of `3600` or remove it.
- A later release can add classes. `ops "$API/v1/admin/notifications/classes" | jq` lists them all.

## Step 6: Test it

In the app, use **Report a problem** (in the sidebar, or under More on a phone) and send a test report.
Within a few seconds the bot writes:

```
[synthara] 📨 New feedback · other
report 01a2be99-2cc1-7d18-a6e0-c260bb11fa7b
user 01a2be98-c37f-7fde-a2eb-741ad79ba632
```

The messages hold IDs only, never what a user wrote. Read the report in the admin panel.

## What Telegram can't tell you

The API sends the alerts, and they travel through Redis. So there is **no message** when:

- the server or the API is down;
- Redis is down;
- PostgreSQL is down, because the list of recipients is there.

An alert that can't be sent is lost, and there is no retry later. After a Redis outage you may get only
"Health restored".

Cover this from outside: in the monitoring service that already watches the backups, add an HTTP check of
`https://<api-host>/health/ready`. It answers `503` when PostgreSQL or Redis is down.

## Later changes

| Change | Do this |
|---|---|
| Another admin | They repeat steps 4 and 5 with their own account. Alerts are per person. |
| Another chat or phone number | Repeat step 4. The new chat replaces the old one, and your alerts stay chosen. |
| Stop all alerts | `ops -X DELETE "$API/v1/admin/notifications/telegram"` |
| Someone leaves | Take away their admin role. Messages stop at once. |
| The token leaked | @BotFather → `/revoke`, then steps 2 and 3. The links keep working. |
| Another bot | Steps 1 to 3, then every admin repeats step 4. A bot can't write to somebody who never started it. |

## Troubleshooting

| Symptom | Cause |
|---|---|
| `503`, "Telegram notifications are not configured" | No token in the container. Repeat step 3. |
| `503`, "Failed to resolve the Telegram bot username" | The token is wrong or revoked, or the server can't reach `api.telegram.org`. |
| `401` | The token expired, or the account isn't an admin of this product. |
| The bot doesn't answer **Start** | Look for `telegram.getupdates_conflict` in the logs. Otherwise `WORKER_MODE` is `api_only`: the workers are off. |
| "Link token is invalid or expired" | Older than 15 minutes, already used, or replaced by a newer one. Request another. |
| Linked, but nothing arrives | `ops "$API/v1/admin/notifications/preferences"` is probably empty. Do step 5. |
| `telegram.send_failed` in the logs | You blocked the bot, or Telegram was unreachable. |
| Only some alerts arrive | Product alerts reach only admins of that product. |
