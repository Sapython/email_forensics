# Gmail Import and `.eml` Upload Deployment

This is the operator guide for the mailbox import implemented in the backend and
`runner-email`. The target public origin is **`https://forensics.sapython.me`**; the Gmail
OAuth redirect URI registered in Google Cloud must be exactly:

```text
https://forensics.sapython.me/api/v1/oauth/gmail/callback
```

No trailing slash, no `www`, and the same scheme/host/path in Google Cloud and in
`PROD_GMAIL_REDIRECT_URI` / `GMAIL_REDIRECT_URI`.

For password/app-password **IMAP and POP3** connections created through
`POST /api/v1/connections`, see [`imap-pop3-import.md`](imap-pop3-import.md).

## What is implemented

- `.eml` upload: raw bytes are SHA-256 addressed and stored in MinIO under
  `investigations/<investigation_id>/emails/<sha256>.eml`, with metadata in Postgres.
- Gmail OAuth2 + PKCE using read-only scope `gmail.readonly` (`access_type=offline`,
  `prompt=consent`). Refresh tokens and access tokens are encrypted at rest.
- Gmail initial and incremental sync of **INBOX** messages via the Gmail REST API. Raw
  RFC 822 bytes are never parsed by the connector and are never sent through RabbitMQ.
- Idempotent ingestion/deduplication on `(investigation_id, sha256)` and
  `(connection_id, investigation_id, provider_message_id)`.
- Celery pipeline: `orchestration.request_parse` → `runner_email.parse_email_object`
  (reads raw `.eml` from MinIO, writes the parsed summary without attachment bytes to
  `investigations/<investigation_id>/parsed/<sha256>.json`, returns only `{"ok": true}`)
  → `orchestration.finalize_parsed` (reads that summary and stores metadata/status). Only
  small status dicts cross Celery/RabbitMQ/Redis, so message bodies never appear in Celery
  result payloads or worker log lines.
- Scheduled incremental sync every 15 minutes by Celery beat, plus a manual sync
  endpoint. Per-mailbox Redis locks prevent concurrent syncs.
- Pending parse recovery task every 5 minutes for rows left pending by a broker/runner
  outage.
- Shared API-key protection on mailbox/import routes. The Gmail OAuth callback is
  protected by single-use, 10-minute Redis state (Google's redirect cannot send
  `X-API-Key`).

## Google Cloud setup

1. Create/select a Google Cloud project and enable **Gmail API**.
2. Configure **OAuth consent screen**:
   - User type: **External**.
   - While testing, keep publishing status **Testing** and add your Google account under
     **Test users**.
   - Scopes: `openid`, `email`, `https://www.googleapis.com/auth/gmail.readonly`.
3. **Credentials → Create credentials → OAuth client ID → Web application**.
   - Authorized redirect URI:
     `https://forensics.sapython.me/api/v1/oauth/gmail/callback`
4. Put the **Client ID** in `.env.prod` as `PROD_GOOGLE_CLIENT_ID` (non-secret).
5. Put the **Client secret** in `secrets/google_client_secret` (file-backed Docker secret,
   mode 600). Do not put it in `.env.prod`.

> Publishing a public Google app with `gmail.readonly` requires Google restricted-scope
> verification. For a single analyst/team deployment, Testing mode with listed test users
> is sufficient.

## Production deployment

From the repository root:

```bash
cp .env.prod.example .env.prod
# Keep the forensics.sapython.me URLs, then set PROD_GOOGLE_CLIENT_ID.
$EDITOR .env.prod

./scripts/generate-secrets.sh
printf '%s' '<google-oauth-client-secret>' > secrets/google_client_secret
chmod 600 secrets/google_client_secret

# Rebuild because backend dependencies and runner-email's shared service kit changed.
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  build backend-api backend-orchestrator runner-email

# Start the data services and the backend/runner needed for mailbox import.
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  up -d postgres redis rabbitmq minio backend-api backend-orchestrator runner-email

# Confirm the migration completed; the API and orchestrator wait for it.
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  logs backend-migrate
```

Relevant `.env.prod` values:

```dotenv
PROD_PUBLIC_API_URL=https://forensics.sapython.me
PROD_CORS_ORIGINS=https://forensics.sapython.me
PROD_GMAIL_REDIRECT_URI=https://forensics.sapython.me/api/v1/oauth/gmail/callback
PROD_GOOGLE_CLIENT_ID=<your-web-client-id>.apps.googleusercontent.com
```

Production Compose has no built-in reverse proxy and publishes no host ports. Terminate
TLS for `forensics.sapython.me` in your ingress/reverse proxy and forward it to
`backend-api:8000` on the Compose `app` network (project network name
`email-forensics-prod_app`). Forward `Host` and `X-Forwarded-Proto` so callback URLs and
logs show HTTPS. If the proxy is outside this Compose project, attach it to that network or
add a deployment-specific Compose override.

On Dokploy, attach the HTTPS domain to `backend-api` on container port `8000`.
Set `PROD_GOOGLE_CLIENT_ID` in the Compose environment and store the OAuth
client secret in the persistent `files/secrets/google_client_secret` mount
described in the [Dokploy setup](../README.md#dokploy), then redeploy.

Generated secret files used by mailbox import:

| File | Purpose |
| --- | --- |
| `secrets/api_key` | Sent by clients as `X-API-Key`; read via `API_KEY_FILE` |
| `secrets/token_encryption_key` | Encrypts stored Gmail tokens; keep stable and backed up |
| `secrets/google_client_secret` | Google OAuth Web client secret; operator-supplied |

`generate-secrets.sh` preserves existing secret files. If `token_encryption_key` is lost or
rotated, existing mailbox tokens cannot be decrypted and the Gmail account must be
reconnected. `google_client_secret` is created empty with a note until you populate it.

For local development, set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and the local
redirect URI in `.env` (or add `http://api.localhost:8080/api/v1/oauth/gmail/callback` as an
additional Authorized redirect URI), then run the dev migration:

```bash
docker compose up -d --build postgres redis rabbitmq minio backend-api backend-orchestrator runner-email
docker compose exec backend-api python -m app.migrate upgrade head
```

Local `.env.example` defaults use `API_KEY=dev-api-key` and
`GMAIL_REDIRECT_URI=http://api.localhost:8080/api/v1/oauth/gmail/callback`.

## API walkthrough

Use the generated `secrets/api_key` in production (or `dev-api-key` locally).

### 1. Upload an `.eml` file

```bash
export BASE=https://forensics.sapython.me
export API_KEY="$(cat secrets/api_key)"

curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -F file=@/tmp/test.eml \
  "$BASE/api/v1/investigations/inv-1/emails"
```

Response (`202`): `id`, `created`, `sha256`, `parse_status` (`pending` initially). Repeating
the same upload returns `created: false`.

### 2. Connect a Gmail mailbox

The authorize endpoint requires `X-API-Key`. Open the returned `authorize_url` in a browser
and complete Google consent.

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "$BASE/api/v1/oauth/gmail/authorize?investigation_id=inv-1&display_name=Case%20Mailbox"
```

Google redirects the browser to the callback, which returns JSON containing
`connection_id`, `email_address`, `investigation_id`, `display_name`, and `status`. The
callback is intentionally not API-key protected because Google's redirect cannot attach
that header; its single-use OAuth state is the protection.

Only the signed-in account's Gmail **INBOX** is imported. The app is read-only: it never
marks messages read, changes labels, sends mail, or deletes anything.

### 3. Start an import sync

```bash
export CONNECTION_ID="<connection_id from callback>"

curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"investigation_id":"inv-1"}' \
  "$BASE/api/v1/connections/$CONNECTION_ID/sync"
```

The response (`202`) is an import job. Poll it with:

```bash
export JOB_ID="<job id>"
curl -s -H "X-API-Key: $API_KEY" "$BASE/api/v1/import-jobs/$JOB_ID"
```

Job status values: `queued`, `running`, `succeeded`, `failed`, `skipped` (a sync was
already running for that mailbox). The first sync is `initial`; later syncs are
`incremental`. Active connections are also synced automatically every 15 minutes.

### 4. List imported messages

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "$BASE/api/v1/investigations/inv-1/emails"
```

Each row shows `parse_status` (`pending`, `parsed`, `failed`), subject/from once parsed,
SHA-256, MinIO key, Gmail provider message ID, folder, and timestamps.

### Other connection endpoints

```text
GET    /api/v1/connections             List mailboxes (never returns secrets/tokens)
GET    /api/v1/connections/{id}        One mailbox
DELETE /api/v1/connections/{id}        Delete mailbox connection; imported evidence is kept
GET    /api/v1/import-jobs/{job_id}    Job status and counters
POST   /api/v1/connections/{id}/sync   Queue a sync (optional body {"investigation_id": "..."})
```

All of these require `X-API-Key`.

## Sync correctness and failure behavior

- Initial sync captures Gmail's `historyId` from `/profile` **before** listing INBOX
  messages. It keeps the cursor empty while batches are imported and writes
  `{"history_id": "<captured>"}` only after the complete listing finishes. A crash mid-sync
  repeats the listing; dedupe absorbs already-imported messages instead of skipping mail.
- Incremental sync processes all `/history` pages using the previous `history_id` and only
  advances to the newest history ID at the end. If Gmail returns `404` for an expired
  history cursor, the connector falls back to a fresh initial sync. If an individual
  message ID returns `404` because it was permanently deleted before fetch, that message
  is skipped and logged rather than wedging every later sync.
- Tokens refresh when less than 5 minutes remain. A rotated `refresh_token` is persisted. A
  refresh rejection (`400`/`401`/`403`) or Gmail auth rejection marks the mailbox
  `needs_reauth`; the job fails with a clear message and scheduled syncs stop until the
  mailbox is reconnected.
- Transient Gmail `429`/`5xx`/network failures raise `RetryableSyncError`; the Celery task
  retries up to 5 times with backoff (60s up to 900s). Cursor checkpoints resume from the
  last fully processed batch.
- The sync lock uses `lock:sync:<connection_id>` in Redis DB 0 with an owner token, TTL
  refresh per batch, and owner-checked release.

## Verification checklist after deploy

```bash
# Health and docs through your HTTPS ingress
curl -s https://forensics.sapython.me/health

# Unauthenticated mailbox endpoint must be 401 once API_KEY_FILE is configured
curl -s -i https://forensics.sapython.me/api/v1/connections

# Authenticated empty list should be 200 []
curl -s -H "X-API-Key: $(cat secrets/api_key)" \
  https://forensics.sapython.me/api/v1/connections
```

Upload a small `.eml`, confirm the row moves from `pending` to `parsed`, then connect Gmail
and run the initial sync. Check `docker compose --env-file .env.prod -f
docker-compose.prod.yml logs -f backend-api backend-orchestrator runner-email` if a job
stays queued or pending.

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Authorize returns `503 Gmail OAuth is not configured` | Missing `PROD_GOOGLE_CLIENT_ID`, empty/missing `secrets/google_client_secret`, or missing redirect URI | Set client ID, populate secret file, restart backend-api; check `GMAIL_REDIRECT_URI` |
| Google shows `redirect_uri_mismatch` | Google Cloud redirect URI differs from `https://forensics.sapython.me/api/v1/oauth/gmail/callback` | Register the exact URI in the same Google OAuth Web client |
| Callback returns `invalid or expired state` | State older than 10 minutes, already used, or Redis restarted | Start authorize again; check Redis connectivity/logs |
| Callback returns `Google rejected the authorization code` | Code reused/expired or redirect URI mismatch | Retry with a fresh authorize URL |
| Job `failed` and connection `needs_reauth` | Refresh token revoked/expired, app Testing user removed, or missing consent | Re-run authorize for the mailbox; verify `prompt=consent` and `access_type=offline` are in the Google URL |
| Upload returns `202` but stays `pending` | `runner-email` or `backend-orchestrator` down, or wrong queue | Check `runner-email` consumes `runner_email`; recovery re-enqueues pending rows after 2 minutes |
| `parse_status=failed` | MinIO object unreadable or parser error | Check `parse_error`, MinIO connectivity/credentials; re-uploading the same `.eml` resets failed rows to pending |
| Row stays `pending` after runner success | Parsed summary object missing from MinIO or `finalize_parsed` failed | Check backend-orchestrator logs and `investigations/<id>/parsed/<sha256>.json` in MinIO; recovery re-enqueues pending parses every 5 minutes |
| `Could not enqueue sync job` (503) | RabbitMQ unavailable from backend-api | Check RabbitMQ health/logs and retry the sync request |
| `Stored secret cannot be decrypted` | `token_encryption_key` changed/lost | Restore original key or reconnect the Gmail mailbox |
| `skipped` job | Another sync for that mailbox is running | Wait for the active job; check `lock:sync:<connection_id>` TTL only if a worker died unexpectedly |

Logs contain connection/job IDs, providers, counts, and HTTP status codes only. They do not
log OAuth tokens, client secrets, authorization headers, or message bodies.
