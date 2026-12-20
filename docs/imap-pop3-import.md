# IMAP and POP3 Mailbox Import

This guide covers password/app-password mailbox imports created through
`POST /api/v1/connections`. Gmail OAuth is separate; see
[`gmail-import-deployment.md`](gmail-import-deployment.md).

## Supported connections

| Provider | Transport | Credentials | Sync cursor | Raw fetch |
| --- | --- | --- | --- | --- |
| `imap` | `ssl` (default port 993) or `starttls` (default port 143) | `username` + `password`/app password | `{"uidvalidity": <int>, "last_uid": <int>}` | `EXAMINE` read-only + `UID FETCH ... (UID BODY.PEEK[])` |
| `pop3` | `ssl` (default port 995) or `starttls` (default port 110) | `username` + `password`/app password | `{"uidls": ["...", "..."]}` | `UIDL` + `RETR`; never `DELE` |

Both providers feed the same ingestion pipeline as `.eml` uploads and Gmail:
raw bytes are SHA-256 addressed in MinIO, deduplicated in Postgres, parsed by
`runner-email`, and finalized by `backend-orchestrator`. Active connections are
synced every 15 minutes by Celery beat, and can be synced manually at any time.

Plaintext IMAP/POP3 without TLS is intentionally not supported. Certificate
verification and hostname checking are always enabled; there is no
"ignore certificate errors" switch.

## Create a connection

```http
POST /api/v1/connections
X-API-Key: <api_key>
Content-Type: application/json
```

### IMAP example

```json
{
  "provider": "imap",
  "display_name": "Work mailbox",
  "investigation_id": "inv-1",
  "email_address": "analyst@example.com",
  "config": {
    "host": "imap.example.com",
    "port": 993,
    "security": "ssl",
    "mailbox": "INBOX",
    "batch_size": 50,
    "since": "2024-01-01"
  },
  "credentials": {
    "username": "analyst@example.com",
    "password": "app-password-here"
  }
}
```

Field notes:

- `host` is a hostname or IP literal only; URLs, paths, and credentials in the
  host are rejected. IDNs are converted to punycode.
- `port` is optional. Defaults: IMAP `993` for `ssl`, `143` for `starttls`;
  POP3 `995` for `ssl`, `110` for `starttls`.
- `security`: `"ssl"` (implicit TLS) or `"starttls"`.
- `mailbox`: IMAP mailbox to examine, default `"INBOX"`. Use the server's
  mailbox name, e.g. `[Gmail]/All Mail` for Gmail IMAP when importing all mail.
- `batch_size`: 1–200, default 50.
- `since`: optional `YYYY-MM-DD`. Applies an IMAP `SINCE` search when the
  mailbox has no cursor yet or after `UIDVALIDITY` resets. It does not apply to
  incremental searches with an existing cursor.
- `email_address` is optional metadata. If omitted and `username` contains
  `@`, the username is stored as the address.

Gmail via IMAP with a Google app password works through the `imap` provider
(`imap.gmail.com`, port 993, `ssl`). Accounts requiring OAuth without app
passwords should use the Gmail API OAuth connector instead.

### POP3 example

```json
{
  "provider": "pop3",
  "display_name": "Legacy POP mailbox",
  "investigation_id": "inv-2",
  "config": {
    "host": "pop.example.com",
    "port": 995,
    "security": "ssl",
    "batch_size": 50
  },
  "credentials": {
    "username": "analyst@example.com",
    "password": "app-password-here"
  }
}
```

POP3 has no mailbox/folder selection and no `since` option. `mailbox` is
rejected on POP3 configs. `batch_size` behaves the same as IMAP.

### Response

`201 Created` returns connection metadata including `id`, `provider`,
`display_name`, `email_address`, `investigation_id`, `config`, `status`, and
timestamps. Credentials are never returned. `config` echoes the non-secret
settings using ISO dates. Unknown fields in `config` or `credentials` are
rejected. The stored `encrypted_secrets` column contains the encrypted
username/password blob and is never serialized by the API.

Validation errors return `422` without echoing submitted input, so invalid
password payloads do not come back in error responses. A blocked or invalid
host returns `400`.

## Start a sync

```bash
export BASE=https://forensics.sapython.me
export API_KEY="$(cat secrets/api_key)"

curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "imap",
    "display_name": "Work mailbox",
    "investigation_id": "inv-1",
    "config": {"host": "imap.example.com", "security": "ssl", "mailbox": "INBOX"},
    "credentials": {"username": "analyst@example.com", "password": "app-password"}
  }' \
  "$BASE/api/v1/connections"

export CONNECTION_ID="<connection id from response>"

curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"investigation_id": "inv-1"}' \
  "$BASE/api/v1/connections/$CONNECTION_ID/sync"
```

Poll `GET /api/v1/import-jobs/{job_id}` until `status` is `succeeded`/`failed`,
then list evidence with `GET /api/v1/investigations/{investigation_id}/emails`.

Connection sync mode is `initial` when `cursor` is empty and `incremental` once
any provider cursor exists. The job response is `202` and includes
`imported_count`/`skipped_count`, updated after each committed batch.

To replace wrong credentials, delete the connection and create a new one:

```bash
curl -s -X DELETE -H "X-API-Key: $API_KEY" \
  "$BASE/api/v1/connections/$CONNECTION_ID"
```

Deleting a connection keeps imported evidence rows (their `connection_id`
becomes `NULL`). If authentication was rejected, the connection status becomes
`needs_reauth`; manual sync returns `409` and scheduled sync stops for it.

## Protocol and cursor semantics

### IMAP

- Opens the mailbox with `select(mailbox, readonly=True)` → IMAP `EXAMINE`.
- Fetches raw bytes using `UID FETCH <set> (UID BODY.PEEK[])`; this never sets
  `\Seen`. No `STORE`, `COPY`, `MOVE`, `EXPUNGE`, or delete commands are sent.
- Cursor stores `uidvalidity` and `last_uid`. `UID SEARCH UID <last_uid+1>:*`
  results are filtered to UIDs strictly greater than `last_uid`, because `*`
  can return the old highest UID when no new mail exists.
- If `UIDVALIDITY` is missing or differs from the cursor, the cursor resets and
  the mailbox is re-listed (applying `since` if configured). Provider message
  IDs include validity: `imap:<uidvalidity>:<uid>`, so a reused UID after a
  reset cannot collide with a different old message. Raw SHA-256 dedupe avoids
  duplicating the same message bytes after re-listing.
- Batches commit both cursor and job counters together. A crash between batches
  resumes after the last committed batch; a crash within a batch re-fetches it
  and dedupe absorbs the overlap.
- If a listed UID is missing from the `FETCH` response (for example it was
  expunged between search and fetch), it is logged and skipped, and the cursor
  advances past the batch so one vanished message cannot wedge every sync.
- An empty mailbox still saves `{"uidvalidity": <v>, "last_uid": 0}` so the next
  sync is treated as incremental.

### POP3

- Uses `UIDL` to obtain stable unique IDs and `RETR` to fetch each message.
  `DELE` is never issued; mail stays on the server and the maildrop is unlocked
  by `QUIT`.
- Cursor stores the handled UIDLs in `uidls`. Each sync only retrieves UIDLs not
  already in that list. A batch commits the cursor after its messages are
  ingested; an interrupted batch is re-fetched and deduplicated.
- Provider message IDs are `pop3:<uidl>`. POP3 UIDL is mandatory: servers that
  reject `UIDL` fail with a clear protocol error instead of falling back to
  unstable message numbers.
- POP3 has no folders and no server-side read/unread flags, so imported rows use
  `folder="INBOX"`.
- `poplib` removes CRLF and dot-stuffing from `RETR` lines; the connector
  reconstructs canonical RFC 822 bytes by joining lines with CRLF and appending
  the final CRLF. Byte-for-byte comparison with the sender's original message
  may differ in line endings/dot-stuffing; the POP3 wire representation is what
  is stored.
- The cursor stores all seen UIDLs as JSON. This is simple and reliable for
  typical mailboxes but grows with mailbox size; very large POP3 mailboxes
  should use IMAP instead.

## Security

### Credential encryption

`credentials.password` and `credentials.username` are encrypted at rest using
`TOKEN_ENCRYPTION_KEY` (or `APP_SECRET_KEY` fallback in development). Rotating
that key makes existing connections undecryptable; recreate them. Credentials
are decrypted only in the orchestrator worker while opening a sync connection.
Authorization headers, passwords, and raw messages are not logged.

### SSRF / internal network protection

When creating a connection and again immediately before each socket connect,
the host is resolved and every returned address must be globally routable.
Loopback, RFC1918 private, link-local/metadata (`169.254.169.254`), unique-local
IPv6, and mixed public/private DNS answers are rejected with `400` or a failed
job.

The connectors pin the TCP connection to the validated IP while using the
original hostname for TLS SNI and certificate verification, closing the
DNS-rebinding gap between validation and connect.

For a trusted internal/dev IMAP or POP3 server, the operator can explicitly
opt in:

```dotenv
# .env (dev) or .env.prod (production)
MAILBOX_ALLOW_PRIVATE_HOSTS=true
# production Compose variable:
PROD_MAILBOX_ALLOW_PRIVATE_HOSTS=true
```

This is an operator-only environment flag, never a per-request field. Keep it
`false` on public deployments unless the backend's egress is intentionally
allowed to reach trusted internal mail servers.

### Failure classification

- Authentication rejection (`AUTHENTICATIONFAILED`, POP3 `-ERR [AUTH]`, etc.):
  connection becomes `needs_reauth`; job fails with a safe message.
- TLS certificate verification failure: job fails as a non-retryable protocol
  error (never silently downgraded).
- DNS resolution failure, socket timeout/refusal, TLS handshake/network error,
  or dropped connection during IMAP/POP3 operations: job is marked `queued` and
  Celery retries up to 5 times with 60s→900s backoff. The connection stays
  `active`; after retry exhaustion, the next 15-minute beat run tries again.
- Missing mailbox, refused STARTTLS, missing `UIDVALIDITY`, unsupported UIDL, or
  malformed server responses: job fails with a protocol/config error; connection
  stays active so it can be fixed and resynced.

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `400 ... non-public address` | Target resolves to loopback/private/link-local, or DNS returns a mix of public and private addresses | Use a public mailbox host; for trusted internal servers set `MAILBOX_ALLOW_PRIVATE_HOSTS=true` / `PROD_MAILBOX_ALLOW_PRIVATE_HOSTS=true` and restart backend services |
| `400 could not resolve mailbox host` | DNS failure or typo | Fix hostname/DNS; API does not store the connection until resolution succeeds |
| `422` on `POST /connections` | Missing/invalid field, unsupported `config` key for that provider, invalid hostname syntax, or control characters in credentials/mailbox | Fix the request; validation responses omit submitted input. Default ports are filled when omitted |
| `needs_reauth` status / `409` on sync | Wrong username/password, app password revoked, or provider disabled password auth | Delete the connection and create it with valid credentials/app password. Gmail may require OAuth API instead |
| `TLS certificate verification failed` | Self-signed/expired certificate or hostname mismatch | Install a trusted certificate matching the hostname; do not disable verification |
| `STARTTLS` refused | Wrong port/security combination | Use `security: "ssl"` on port 993/995, or `security: "starttls"` only if the server advertises STARTTLS on 143/110/custom port |
| `IMAP mailbox '...' could not be opened read-only` | Wrong mailbox name, missing permission, or server doesn't allow EXAMINE | Use the server's exact mailbox name (quote names with spaces in the API JSON only as normal JSON strings); verify with `openssl s_client`/provider settings |
| Sync succeeds but no messages | Empty mailbox, `since` filter excludes older messages, or UID cursor already past them | Check `GET /connections/{id}` config/cursor; remove `since` and create a new connection if older mail is required |
| POP3 `UIDL` protocol error | Server does not implement UIDL | Use IMAP, or enable UIDL on the POP3 server |
| POP3 keeps refetching? | Cursor not committing because batches fail before yield | Check job error/logs; a crashed batch is safely retried and deduped by SHA-256 |
| POP3 import duplicates nothing but cursor is large | `uidls` list includes every handled message | Expected; use IMAP for very large mailboxes |

## Verification commands after deploy

```bash
# Rebuild/restart backend-api and backend-orchestrator after pulling changes.
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  up -d --build backend-api backend-orchestrator

# No new DB migration is required for IMAP/POP3; tables already exist.
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  run --rm backend-api -m app.migrate upgrade head

curl -s -X POST -H "X-API-Key: $(cat secrets/api_key)" \
  -H "Content-Type: application/json" \
  -d '{"provider":"imap","display_name":"Test","investigation_id":"inv-test","config":{"host":"imap.example.com"},"credentials":{"username":"u","password":"p"}}' \
  https://forensics.sapython.me/api/v1/connections
```

If using the local development stack, set `MAILBOX_ALLOW_PRIVATE_HOSTS=true` in
`.env` only when testing against a private/local IMAP/POP3 container.
