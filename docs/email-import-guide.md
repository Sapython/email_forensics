# Building Mailbox Import for Email Forensics: IMAP, Gmail, and Outlook From Scratch

A follow-along guide for adding **email importing** to this project. By the end you will have:

- A place to keep **raw, untouched email evidence** (MinIO) and its metadata (Postgres).
- A working **`.eml` upload** endpoint that feeds the existing `runner-email` parser.
- A **generic IMAP connector** for any mailbox server.
- A **Gmail connector** using OAuth2 + the Gmail API.
- An **Outlook.com connector** using OAuth2 + Microsoft Graph (personal accounts, inbox only).
- Scheduled **incremental sync**, deduplication, job status, and tests.

Everything is written for the conventions already in this repository: FastAPI in `backend/`, Celery workers, shared helpers in `packages/service_kit`, gRPC/Celery parsing in `runners/email`, MinIO, PostgreSQL, and Docker secrets.

> **Who this is for:** you're building the feature by hand and want to understand each piece. Code snippets are sketches you can adapt — they are intentionally small enough to read, not copy-paste-complete production modules.
>
> **Implemented path in this repository:** the Gmail OAuth connector, `.eml` upload pipeline, sync jobs, production secret/compose wiring, and deployment steps for `https://forensics.sapython.me` are documented in [`gmail-import-deployment.md`](gmail-import-deployment.md). Where that implementation differs from the sketches below, it uses more conservative cursor checkpointing (no history-ID advance until all initial pages or incremental history pages are processed) so a worker crash cannot skip mail.

---

## Table of Contents

1. [The big picture](#1-the-big-picture)
2. [Design decisions and why](#2-design-decisions-and-why)
3. [Prerequisites and dependencies](#3-prerequisites-and-dependencies)
4. [Part 1 — Database schema and migrations](#4-part-1--database-schema-and-migrations)
5. [Part 2 — Raw evidence storage in MinIO](#5-part-2--raw-evidence-storage-in-minio)
6. [Part 3 — The `.eml` import pipeline end-to-end](#6-part-3--the-eml-import-pipeline-end-to-end)
7. [Part 4 — FastAPI routes and security baseline](#7-part-4--fastapi-routes-and-security-baseline)
8. [Part 5 — The generic IMAP connector](#8-part-5--the-generic-imap-connector)
9. [Part 6 — Shared OAuth2 machinery](#9-part-6--shared-oauth2-machinery)
10. [Part 7 — The Gmail connector](#10-part-7--the-gmail-connector)
11. [Part 8 — The Outlook.com connector](#11-part-8--the-outlookcom-connector)
12. [Part 9 — Sync jobs, scheduling, and locking](#12-part-9--sync-jobs-scheduling-and-locking)
13. [Part 10 — Testing](#13-part-10--testing)
14. [Part 11 — Operations and troubleshooting](#14-part-11--operations-and-troubleshooting)
15. [Going further](#15-going-further)
16. [Appendix: env vars, endpoints, schema reference](#16-appendix)

---

## 1. The big picture

### The flow

```
   .eml upload          IMAP (imaplib)          Gmail API             Outlook Graph
        │                     │                     │                        │
        └─────────────────────┴──────────┬──────────┴────────────────────────┘
                                         ▼
                          connector returns raw RFC 822 bytes
                                         ▼
                      ┌──────────────────────────────────────┐
                      │  ingestion service (backend)         │
                      │  • sha256                            │
                      │  • dedupe in Postgres                │
                      │  • store raw .eml in MinIO           │
                      │  • insert imported_messages row      │
                      │  • enqueue parse via Celery chain    │
                      └──────────────────────────────────────┘
                                         ▼
                      ┌──────────────────────────────────────┐
                      │  runner-email worker (`runner_email`)│
                      │  downloads raw .eml, runs            │
                      │  parse_email() → summary JSON        │
                      └──────────────────────────────────────┘
                                         ▼
                      ┌──────────────────────────────────────┐
                      │  backend finalize task               │
                      │  stores parsed metadata, status      │
                      │  (later: dispatch to analysis/scoring│
                      │   and runner-attachment)             │
                      └──────────────────────────────────────┘
```

### What already exists in this repo

| Thing | Where | Why it matters here |
| --- | --- | --- |
| FastAPI app factory | `backend/app/main.py` | Add routers here. |
| Backend Celery app | `backend/app/worker.py` | Add orchestration tasks and beat schedule. Queue: `orchestration`. |
| Shared env helpers | `packages/service_kit/email_forensics_kit/config.py` | `env`, `env_int`, `env_bool`, `env_or_file` (handles Docker `*_FILE` secrets). |
| Celery factory | `create_celery_app` in the same file | Broker RabbitMQ, result backend Redis, JSON serialization. |
| MIME parser | `runners/email/app/service.py` | `parse_email(investigation_id, raw_message)` and `summary(parsed)`. Do **not** write a second parser. |
| Runner email Celery task | `runners/email/app/worker.py` | `runner_email.parse_email` (currently takes base64 JSON). Queue: `runner_email`. |
| MinIO | compose service `minio`, bucket `email-forensics` | Raw `.eml` storage. |
| Postgres | compose service `postgres` | Metadata, connections, cursors, jobs. |
| Redis | compose service `redis` | Celery result backend + our OAuth state and sync locks. |
| Mailpit | compose service `mailpit`, SMTP on `1025` | Dev-only SMTP sink. Not an IMAP server. |

Compose already passes the needed env vars to `backend-api`, `backend-orchestrator`, and `runner-email`:

```text
POSTGRES_HOST / POSTGRES_PORT / POSTGRES_DB / POSTGRES_USER / POSTGRES_PASSWORD[_FILE]
MINIO_ENDPOINT / MINIO_ACCESS_KEY / MINIO_SECRET_KEY[_FILE] / MINIO_SECURE
REDIS_HOST / REDIS_PORT / REDIS_PASSWORD[_FILE]
RABBITMQ_HOST / RABBITMQ_PORT / RABBITMQ_USER / RABBITMQ_PASSWORD[_FILE]
APP_SECRET_KEY[_FILE]
```

---

## 2. Design decisions and why

1. **Raw bytes are the source of truth.** Store the exact `.eml` in MinIO before parsing anything. Parsing is lossy (the current parser keeps one value per lowercase header, losing duplicate `Received:` order), so the original message is what you re-parse, re-run models on, or hand to a court.
2. **Connectors only fetch.** Each provider module returns raw MIME plus a few identifiers. It never parses bodies or touches analysis. `runner-email` stays the single parser.
3. **At-least-once fetch + idempotent store.** Network retries are unavoidable. Deduplicate on `(provider, provider_message_id)` and on `sha256(raw)`. Advancing a cursor a little late only causes harmless re-fetches.
4. **Read-only.** Use IMAP `EXAMINE`/`BODY.PEEK[]`, Gmail `gmail.readonly`, Graph `Mail.Read`. Importing an email must never mark it read or change labels.
5. **Provider-neutral storage.** `gmail`, `outlook`, and `imap` all produce the same `ImportedMessage` rows, so analysis/scoring doesn't care where mail came from.
6. **No large bodies through RabbitMQ.** A message body lives in MinIO; Celery tasks pass the object key, not base64 bytes. (The existing `runner_email.parse_email` task accepts base64 — we'll add an object-key variant rather than push megabytes through the broker.)
7. **Tokens are encrypted at rest and never logged or returned by the API.** OAuth client secrets use `env_or_file` so production gets them from `/run/secrets`.

---

## 3. Prerequisites and dependencies

### Tools

- `uv` (Python project management in this repo)
- Docker + Docker Compose
- Optional: `psql`, `mc` (MinIO client), or use `docker compose exec`
- For OAuth testing, a public HTTPS API domain (you mentioned a VPS) so redirect URIs are simple HTTPS URLs.

### Start the services you need

```bash
docker compose up -d postgres redis rabbitmq minio minio-client runner-email backend-api backend-orchestrator
```

Verify:

```bash
curl -s http://api.localhost:8080/health
docker compose logs -f runner-email
```

### New Python dependencies

You need:

| Package | Where | Why |
| --- | --- | --- |
| `minio` | `packages/service_kit` (so backend **and** runner-email can use it) | S3 client for raw `.eml` storage |
| `cryptography` | `backend` | Encrypt OAuth tokens / IMAP passwords at rest (Fernet) |
| `httpx` | `backend` | Gmail + Graph + OAuth token HTTP calls. Currently only a dev dependency at repo root. |
| `alembic` | `backend` | Schema migrations |

You do **not** need `google-api-python-client`, `msal`, or `imapclient`: plain `httpx` for REST OAuth/API calls and stdlib `imaplib` keep the distroless image small and the code transparent.

Add to the appropriate `pyproject.toml` files:

```toml
# packages/service_kit/pyproject.toml
dependencies = [
    "celery[redis]>=5.4,<6",
    "email-forensics-contracts",
    "grpcio>=1.81.2,<2",
    "minio>=7.2,<8",
]
```

```toml
# backend/pyproject.toml
dependencies = [
    "alembic>=1.13,<2",
    "cryptography>=43,<46",
    "email-forensics-contracts",
    "email-forensics-service-kit",
    "fastapi>=0.115,<1",
    "httpx>=0.27,<1",
    "psycopg[binary]>=3.2,<4",
    "pydantic>=2.9,<3",
    "sqlalchemy>=2.0,<3",
    "uvicorn[standard]>=0.30,<1",
]
```

Then refresh the lockfile and install locally so editors/tests see the packages:

```bash
uv lock
uv sync
```

> **Docker images:** the dev and prod Dockerfiles run `pip install` from each service's `pyproject.toml`, so rebuilding picks up these deps automatically. No Dockerfile edits are needed for the Python packages themselves.

---

## 4. Part 1 — Database schema and migrations

### 4.1 New backend layout

Create these files (you'll fill them in across the guide):

```text
backend/app/
  db.py                    # engine + session factory + get_db dependency
  models.py                # SQLAlchemy models
  crypto.py                # encrypt/decrypt tokens & passwords
  storage.py               # thin wrapper over shared MinIO helpers
  migrate.py               # programmatic Alembic runner
  migrations/
    env.py
    script.py.mako
    versions/
      0001_initial.py
  ingestion/
    __init__.py
    types.py               # FetchedMessage, Connector protocol
    service.py             # ingest_raw_message, dedupe, enqueue chain
    imap.py
    gmail.py
    outlook.py
    oauth.py               # shared state/PKCE/authorize/token logic
    sync.py                # connection sync orchestration + locks
  routes/
    __init__.py
    emails.py
    connections.py
    oauth.py
```

Why put migrations inside the `app` package with a programmatic runner? The production backend image is distroless and only copies installed Python packages into `/opt/python-packages`; there is no shell and no `alembic` CLI on `PATH`. Shipping migrations as package modules under `app.migrations` and running `python3.11 -m app.migrate upgrade head` works identically in dev and prod.

### 4.2 Postgres connection helper

Add a URL helper to `packages/service_kit/email_forensics_kit/config.py` (next to `redis_url` / `rabbitmq_url`):

```python
def postgres_url() -> str:
    host = env("POSTGRES_HOST", "localhost")
    port = env_int("POSTGRES_PORT", 5432)
    database = env("POSTGRES_DB", "emailforensic") or "emailforensic"
    user = env("POSTGRES_USER", "emailforensic") or "emailforensic"
    password = env_or_file("POSTGRES_PASSWORD", "") or ""
    return (
        f"postgresql+psycopg://{_quote(user)}:{_quote(password)}"
        f"@{host}:{port}/{database}"
    )
```

Export it from `packages/service_kit/email_forensics_kit/__init__.py`.

> Compose sets `POSTGRES_PASSWORD` in dev and `POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password` in production, which is exactly what `env_or_file` resolves.

Then `backend/app/db.py`:

```python
from __future__ import annotations

from collections.abc import Generator

from email_forensics_kit import postgres_url
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

engine = create_engine(postgres_url(), pool_pre_ping=True, pool_size=5)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session
```

Use `SessionLocal()` directly in Celery tasks, and `Depends(get_db)` in FastAPI routes.

### 4.3 Encryption helper

`backend/app/crypto.py`:

```python
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from email_forensics_kit import ConfigError, env_or_file


def _fernet() -> Fernet:
    # Dedicated key is better; falling back to APP_SECRET_KEY keeps setup simple.
    secret = env_or_file("TOKEN_ENCRYPTION_KEY") or env_or_file("APP_SECRET_KEY")
    if not secret:
        raise ConfigError("TOKEN_ENCRYPTION_KEY or APP_SECRET_KEY must be set")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def encrypt_json(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return _fernet().encrypt(raw).decode()


def decrypt_json(token: str) -> dict[str, Any]:
    try:
        return json.loads(_fernet().decrypt(token.encode()))
    except InvalidToken as exc:
        raise ConfigError("Stored secret cannot be decrypted (key rotated?)") from exc
```

> **Warning:** rotating `APP_SECRET_KEY` (or `TOKEN_ENCRYPTION_KEY`) makes previously stored tokens undecryptable; users would have to reconnect. Prefer adding a stable `token_encryption_key` Docker secret in production and keeping it backed up. `secrets/README.md` should document it as an operator-supplied secret.

### 4.4 Models

`backend/app/models.py` — three tables to start:

```python
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class MailboxConnection(Base):
    __tablename__ = "mailbox_connections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    provider: Mapped[str] = mapped_column(String(20))  # gmail | outlook | imap
    display_name: Mapped[str] = mapped_column(String(200))
    email_address: Mapped[str | None] = mapped_column(String(320), nullable=True)
    investigation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    config: Mapped[dict] = mapped_column(JSONB, default=dict)  # host, port, mailbox...
    encrypted_secrets: Mapped[str] = mapped_column(Text)       # Fernet JSON blob
    cursor: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="active")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ImportJob(Base):
    __tablename__ = "import_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    connection_id: Mapped[str | None] = mapped_column(
        ForeignKey("mailbox_connections.id", ondelete="CASCADE"), nullable=True
    )
    investigation_id: Mapped[str] = mapped_column(String(64), index=True)
    mode: Mapped[str] = mapped_column(String(20), default="initial")  # initial|incremental
    status: Mapped[str] = mapped_column(String(20), default="queued")
    imported_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ImportedMessage(Base):
    __tablename__ = "imported_messages"
    __table_args__ = (
        UniqueConstraint("investigation_id", "sha256", name="uq_imported_inv_sha256"),
        UniqueConstraint(
            "connection_id",
            "investigation_id",
            "provider_message_id",
            name="uq_imported_connection_provider",
        ),
        Index("ix_imported_inv_created", "investigation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    connection_id: Mapped[str | None] = mapped_column(
        ForeignKey("mailbox_connections.id", ondelete="SET NULL"), nullable=True
    )
    investigation_id: Mapped[str] = mapped_column(String(64), index=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    internet_message_id: Mapped[str | None] = mapped_column(String(998), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64))
    minio_key: Mapped[str] = mapped_column(String(500))
    folder: Mapped[str | None] = mapped_column(String(200), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    subject: Mapped[str | None] = mapped_column(Text)
    from_address: Mapped[str | None] = mapped_column(String(320))
    parse_status: Mapped[str] = mapped_column(String(20), default="pending")
    parse_error: Mapped[str | None] = mapped_column(Text)
    parsed: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
```

Notes on constraints:

- Postgres treats `NULL`s as distinct in unique constraints, so rows from `.eml` uploads (`connection_id` and `provider_message_id` are `NULL`) don't collide with each other on the second constraint; the `sha256` constraint still dedupes uploads.
- `investigation_id` is just a `String` for now because the investigation model doesn't exist yet in this skeleton. When it does, swap in a real foreign key.
- If you later want one raw message shared across investigations, split `imported_messages` into a global `raw_messages(sha256, minio_key)` table + a per-investigation link table. For now, per-investigation rows with MinIO content-addressed keys (`.../{sha256}.eml`) already avoid duplicate blob storage.

### 4.5 Migrations the distroless-friendly way

Create `backend/app/migrate.py`:

```python
"""Run Alembic migrations programmatically.

Usage:
    python -m app.migrate upgrade head
    python -m app.migrate downgrade -1
"""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from email_forensics_kit import postgres_url


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", postgres_url())
    return cfg


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("usage: python -m app.migrate <alembic command> [args...]")
    command_name, *rest = args
    cfg = alembic_config()
    command_fn = getattr(command, command_name, None)
    if command_fn is None:
        raise SystemExit(f"unknown alembic command: {command_name}")
    command_fn(cfg, *rest)


if __name__ == "__main__":
    main()
```

`backend/app/migrations/env.py` (minimal, offline URL comes from the programmatic config):

```python
from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    connectable = engine_from_config(
        section, prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
```

You'll also need Alembic's standard `script.py.mako` inside `backend/app/migrations/` (copy it from any Alembic project or generate one with `alembic init` in a temp dir). Then write the first revision `backend/app/migrations/versions/0001_initial.py` using `op.create_table(...)` matching the models, and add empty `__init__.py` files in `migrations/` and `migrations/versions/` so setuptools includes them in the package.

> Alternatively, once your models are stable you can autogenerate: temporarily point Alembic at `Base.metadata` and run `alembic revision --autogenerate -m "initial"` from a local checkout, then move the generated file under `app/migrations/versions/`. Review the generated file rather than trusting it blindly.

Run it:

```bash
# dev (bind mount means code and migrations are already in the container)
docker compose exec backend-api python -m app.migrate upgrade head

# prod (distroless entrypoint is /usr/bin/python3.11, so pass -m args directly)
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  run --rm backend-api -m app.migrate upgrade head
```

Check:

```bash
docker compose exec postgres psql -U emailforensic -d emailforensic -c '\dt'
```

You should see `alembic_version`, `mailbox_connections`, `import_jobs`, `imported_messages`.

---

## 5. Part 2 — Raw evidence storage in MinIO

Put the MinIO helpers in `service_kit` so both `backend` (writes raw messages) and `runner-email` (reads raw messages) share one implementation.

`packages/service_kit/email_forensics_kit/storage.py`:

```python
from __future__ import annotations

import hashlib
from io import BytesIO

from minio import Minio

from .config import ConfigError, env, env_bool, env_or_file


def _client() -> Minio:
    endpoint = env("MINIO_ENDPOINT", "minio:9000") or "minio:9000"
    access_key = env("MINIO_ACCESS_KEY")
    secret_key = env_or_file("MINIO_SECRET_KEY")
    if not access_key or not secret_key:
        raise ConfigError("MINIO_ACCESS_KEY / MINIO_SECRET_KEY[_FILE] are required")
    return Minio(
        endpoint,
        access_key=access_key,
        secret_key=secret_key,
        secure=env_bool("MINIO_SECURE", False),
    )


def raw_bucket() -> str:
    return env("MINIO_RAW_BUCKET", "email-forensics") or "email-forensics"


def raw_message_key(investigation_id: str, sha256: str) -> str:
    return f"investigations/{investigation_id}/emails/{sha256}.eml"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ensure_bucket() -> None:
    client = _client()
    bucket = raw_bucket()
    if not client.bucket_exists(bucket):
        client.make_bucket(bucket)


def put_raw_message(key: str, raw: bytes) -> str:
    client = _client()
    ensure_bucket()
    client.put_object(
        raw_bucket(),
        key,
        BytesIO(raw),
        length=len(raw),
        content_type="message/rfc822",
    )
    return key


def get_raw_message(key: str) -> bytes:
    response = _client().get_object(raw_bucket(), key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()
```

Export the helpers from `email_forensics_kit/__init__.py`.

Why content-addressed keys (`{sha256}.eml`)? Re-importing the same message writes the same object idempotently, and the SHA-256 of the raw bytes is forensic evidence you can quote later.

Why store raw in MinIO and not in Postgres? Large binaries bloat the database, backups, and WAL; MinIO handles object storage and the bucket already exists (`minio-client` creates `email-forensics` in Compose).

### Prove it works from a container

```bash
docker compose exec backend-api python -c "
from email_forensics_kit.storage import sha256_hex, put_raw_message, get_raw_message
raw = b'From: a@example.com\nSubject: hi\n\nhello\n'
key = f\"investigations/test/emails/{sha256_hex(raw)}.eml\"
put_raw_message(key, raw)
assert get_raw_message(key) == raw
print('ok', key)
"
```

You can browse it in the MinIO console at `http://minio.localhost:8080`.

---

## 6. Part 3 — The `.eml` import pipeline end-to-end

Starting with `.eml` upload is the best way to prove the whole pipeline before introducing OAuth. The same `ingest_raw_message()` function will later be called by every connector.

### 6.1 Extend `runner-email` to parse from an object key

Add a second task in `runners/email/app/worker.py` next to the existing one:

```python
from email_forensics_kit.storage import get_raw_message
from app.service import parse_email, summary


@celery_app.task(name="runner_email.parse_email_object")
def parse_email_object_task(investigation_id: str, object_key: str) -> dict[str, Any]:
    raw = get_raw_message(object_key)
    parsed = parse_email(investigation_id, raw)
    # summary() drops attachment bytes; the raw file stays in MinIO.
    return {"ok": True, "email": summary(parsed)}
```

Why a new task instead of reusing `parse_email_task`? The existing task takes base64-encoded bytes in the JSON payload. That's fine for an isolated small call, but importing thousands of messages would pump huge base64 blobs through RabbitMQ and Celery's Redis result backend. Passing the MinIO key keeps broker messages tiny.

> `runner-email`'s Compose service already receives the MinIO env vars and depends on `minio` in both dev and prod.

### 6.2 Ingestion service

`backend/app/ingestion/types.py`:

```python
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator, Protocol


@dataclass(slots=True)
class FetchedMessage:
    provider_message_id: str | None
    raw: bytes
    internet_message_id: str | None = None
    folder: str | None = None
    received_at: datetime | None = None


class Connector(Protocol):
    """A connector yields batches of messages plus the cursor checkpoint."""

    def fetch_batches(
        self, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        ...
```

`backend/app/ingestion/service.py`:

```python
from __future__ import annotations

from datetime import datetime
from typing import Any

from email_forensics_kit.storage import put_raw_message, raw_message_key, sha256_hex
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ImportedMessage


def ingest_raw_message(
    session: Session,
    *,
    investigation_id: str,
    raw: bytes,
    connection_id: str | None = None,
    provider_message_id: str | None = None,
    internet_message_id: str | None = None,
    folder: str | None = None,
    received_at=None,
) -> tuple[ImportedMessage, bool]:
    """Store raw bytes + metadata, enqueue parsing. Returns (row, created)."""

    digest = sha256_hex(raw)

    existing = session.scalar(
        select(ImportedMessage).where(
            ImportedMessage.investigation_id == investigation_id,
            ImportedMessage.sha256 == digest,
        )
    )
    if existing is not None:
        return existing, False

    if connection_id and provider_message_id:
        existing = session.scalar(
            select(ImportedMessage).where(
                ImportedMessage.connection_id == connection_id,
                ImportedMessage.investigation_id == investigation_id,
                ImportedMessage.provider_message_id == provider_message_id,
            )
        )
        if existing is not None:
            return existing, False

    key = raw_message_key(investigation_id, digest)
    put_raw_message(key, raw)

    row = ImportedMessage(
        investigation_id=investigation_id,
        connection_id=connection_id,
        provider_message_id=provider_message_id,
        internet_message_id=internet_message_id,
        sha256=digest,
        minio_key=key,
        folder=folder,
        received_at=received_at,
        parse_status="pending",
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        # Concurrent import of the same message: another transaction won.
        session.rollback()
        existing = session.scalar(
            select(ImportedMessage).where(
                ImportedMessage.investigation_id == investigation_id,
                ImportedMessage.sha256 == digest,
            )
        )
        if existing is None:
            raise
        return existing, False

    enqueue_parse(row.id)
    return row, True


# enqueue_parse is defined in 6.3, once the backend tasks exist:
# it just calls `request_parse.delay(imported_message_id)`.
```

### 6.3 Backend orchestration tasks

Add to `backend/app/worker.py` (below the existing `ping` task):

```python
from celery import chain
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ImportedMessage
from email_forensics_kit.storage import get_raw_message


@celery_app.task(name="orchestration.request_parse")
def request_parse(imported_message_id: str) -> None:
    """Read the row and start runner_email parse -> finalize chain."""

    with SessionLocal() as session:
        row = session.get(ImportedMessage, imported_message_id)
        if row is None:
            return
        investigation_id, object_key = row.investigation_id, row.minio_key

    parse_sig = celery_app.signature(
        "runner_email.parse_email_object",
        args=[investigation_id, object_key],
    ).set(queue="runner_email")   # route to the runner-email worker
    finalize_sig = finalize_parsed.s(imported_message_id)  # orchestration queue
    chain(parse_sig, finalize_sig).apply_async()


@celery_app.task(name="orchestration.finalize_parsed")
def finalize_parsed(result: dict, imported_message_id: str) -> None:
    with SessionLocal() as session:
        row = session.get(ImportedMessage, imported_message_id)
        if row is None:
            return
        if not result.get("ok"):
            row.parse_status = "failed"
            row.parse_error = str(result.get("error") or "parse failed")
        else:
            email = result["email"]
            row.parse_status = "parsed"
            row.parse_error = None
            row.subject = email.get("subject") or None
            row.from_address = email.get("from_address") or None
            row.parsed = email
            if not row.internet_message_id:
                row.internet_message_id = (email.get("headers") or {}).get("message-id")
        session.commit()
```

And update `enqueue_parse()` in `ingestion/service.py`:

```python
def enqueue_parse(imported_message_id: str) -> None:
    from app.worker import request_parse
    request_parse.delay(imported_message_id)
```

**Important routing pitfall:** the backend Celery app's default queue is `orchestration`. If you publish `runner_email.parse_email_object` without `queue="runner_email"`, the message lands in `orchestration` and the `runner-email` worker (which consumes only `-Q runner_email`) never sees it. Alternatively configure `task_routes` on the backend app. Passing `queue=` on the signature is explicit and easy to follow.

Update the import at the top of `ingestion/service.py` accordingly (and avoid circular imports by importing `request_parse` inside the function or moving tasks carefully). In a real codebase you'd factor DB helpers/tasks to avoid import cycles; the local import above avoids `worker -> service -> worker`.

Why a chain and not calling the runner over gRPC? In this repo's Compose setup `runner-email` runs as a **Celery worker**, not a gRPC server (`python -m app.main` is the gRPC entrypoint but Compose doesn't start it). Celery chain works with the existing deployment topology and still uses the exact same `parse_email()` function inside the runner. If you later run `runner-email` in gRPC mode, the backend can call `EmailRunner.ParseEmail` instead — the storage/service boundary stays the same.

**Resilience note:** `ingest_raw_message` commits before enqueuing. If RabbitMQ is briefly down, the row stays `pending`. Add a periodic task that finds rows stuck in `pending` older than a few minutes and calls `enqueue_parse` again (safe because parsing is idempotent).

---

## 7. Part 4 — FastAPI routes and security baseline

### 7.1 Upload + list endpoints

Create `backend/app/routes/emails.py`:

```python
from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.ingestion.service import ingest_raw_message
from app.models import ImportedMessage

router = APIRouter(prefix="/api/v1", tags=["emails"])

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB


@router.post("/investigations/{investigation_id}/emails", status_code=202)
async def upload_email(
    investigation_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="empty file")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file too large")
    row, created = ingest_raw_message(
        db,
        investigation_id=investigation_id,
        raw=raw,
    )
    return {
        "id": row.id,
        "created": created,
        "sha256": row.sha256,
        "parse_status": row.parse_status,
    }


@router.get("/investigations/{investigation_id}/emails")
def list_emails(
    investigation_id: str,
    db: Session = Depends(get_db),
) -> list[dict]:
    rows = db.scalars(
        select(ImportedMessage)
        .where(ImportedMessage.investigation_id == investigation_id)
        .order_by(ImportedMessage.created_at.desc())
    ).all()
    return [
        {
            "id": row.id,
            "sha256": row.sha256,
            "subject": row.subject,
            "from_address": row.from_address,
            "parse_status": row.parse_status,
            "parse_error": row.parse_error,
            "minio_key": row.minio_key,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]
```

Register the router in `backend/app/main.py`:

```python
from app.routes.emails import router as emails_router

# inside create_app():
app.include_router(emails_router)
```

### 7.2 Auth before exposing credentials

The skeleton API has no authentication. Before you add mailbox credentials/OAuth endpoints, add at least a shared API key; replace it with real user auth when the frontend/auth model exists.

Simple dependency (`backend/app/auth.py`):

```python
from __future__ import annotations

import secrets

from email_forensics_kit import env_or_file
from fastapi import Header, HTTPException


def require_api_key(x_api_key: str = Header(default="")) -> None:
    expected = env_or_file("API_KEY")
    if not expected:
        # Fail closed in production; for local learning you can set API_KEY in .env
        raise HTTPException(status_code=503, detail="API key not configured")
    if not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="invalid API key")
```

Attach `dependencies=[Depends(require_api_key)]` to the ingestion/connection/oauth routers. Add `API_KEY=dev-api-key` to `.env.example`, and `api_key` to production secrets + Compose injection (`API_KEY_FILE=/run/secrets/api_key`) once you harden it. Never put OAuth secrets or tokens in `.env.prod`.

Then test the upload path:

```bash
printf 'From: Analyst <a@example.com>\nTo: Team <t@example.com>\nSubject: Test\nMIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\n\nHello world\n' > /tmp/test.eml

curl -s -X POST -H "X-API-Key: dev-api-key" \
  -F file=@/tmp/test.eml \
  http://api.localhost:8080/api/v1/investigations/inv-1/emails

curl -s -H "X-API-Key: dev-api-key" \
  http://api.localhost:8080/api/v1/investigations/inv-1/emails
```

Watch `docker compose logs -f runner-email backend-orchestrator` and confirm the row moves from `pending` to `parsed`.

---

## 8. Part 5 — The generic IMAP connector

### 8.1 The protocol in one page

- IMAP uses **UIDs** that are unique within a mailbox only while its `UIDVALIDITY` is unchanged. Your cursor is `{uidvalidity, last_uid}`; if the server reports a different `UIDVALIDITY`, reset the cursor and resync.
- Use `SELECT ... (readonly=True)` (`EXAMINE`) and `BODY.PEEK[]` instead of `BODY[]` so importing never sets `\Seen`.
- Initial sync: `UID SEARCH ALL`, fetch in batches, process ascending.
- Incremental: `UID SEARCH UID <last_uid+1>:*`. Note `*` always matches the highest UID even if it is ≤ `last_uid`, so filter returned UIDs to `> last_uid`.
- Always use `UID` commands, never sequence numbers.

### 8.2 Connection API for IMAP

`POST /api/v1/connections` body:

```json
{
  "provider": "imap",
  "display_name": "Work mailbox",
  "investigation_id": "inv-1",
  "config": {"host": "imap.example.com", "port": 993, "mailbox": "INBOX"},
  "credentials": {"username": "analyst@example.com", "password": "app-password"}
}
```

Store:

- `config` in `mailbox_connections.config` (non-secret).
- `credentials` encrypted with `encrypt_json()` in `encrypted_secrets`.
- Never include `encrypted_secrets` in any API response.

Note: Gmail over IMAP with an app password also works through this connector, and Outlook.com/Exchange Online basic auth is deprecated — use the API connectors for those.

### 8.3 IMAP connector skeleton

`backend/app/ingestion/imap.py`:

```python
from __future__ import annotations

import imaplib
import re
from datetime import datetime, timezone
from typing import Any, Iterator

from email.utils import parsedate_to_datetime

from .types import FetchedMessage

_UID_RE = re.compile(rb"UID (\d+)")


def _parse_uid(value: bytes) -> int | None:
    match = _UID_RE.search(value)
    return int(match.group(1)) if match else None


class ImapConnector:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        mailbox: str = "INBOX",
        timeout: float = 30.0,
        batch_size: int = 50,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.mailbox = mailbox
        self.timeout = timeout
        self.batch_size = batch_size

    def _connect(self) -> imaplib.IMAP4_SSL:
        client = imaplib.IMAP4_SSL(self.host, self.port, timeout=self.timeout)
        client.login(self.username, self.password)
        return client

    def fetch_batches(
        self, cursor: dict[str, Any]
    ) -> Iterator[tuple[list[FetchedMessage], dict[str, Any]]]:
        client = self._connect()
        try:
            # readonly=True is IMAP EXAMINE: importing never changes flags.
            typ, _ = client.select(self.mailbox, readonly=True)
            if typ != "OK":
                raise RuntimeError(f"cannot select mailbox {self.mailbox!r}")

            _, uidvalidity_data = client.response("UIDVALIDITY")
            uidvalidity = int(uidvalidity_data[0])

            if cursor.get("uidvalidity") != uidvalidity:
                cursor = {"uidvalidity": uidvalidity, "last_uid": 0}

            last_uid = int(cursor.get("last_uid", 0))
            if last_uid == 0:
                typ, data = client.uid("SEARCH", None, "ALL")
            else:
                typ, data = client.uid("SEARCH", None, f"UID {last_uid + 1}:*")
            if typ != "OK":
                raise RuntimeError("IMAP UID SEARCH failed")

            uids = sorted(
                int(u) for u in (data[0] or b"").split() if int(u) > last_uid
            )

            for start in range(0, len(uids), self.batch_size):
                batch = uids[start : start + self.batch_size]
                uid_set = ",".join(str(u) for u in batch)
                typ, fetch_data = client.uid(
                    "FETCH", uid_set, "(UID BODY.PEEK[])"
                )
                if typ != "OK":
                    raise RuntimeError("IMAP UID FETCH failed")

                messages: list[FetchedMessage] = []
                for item in fetch_data:
                    if not isinstance(item, tuple):
                        continue
                    meta, raw = item[0], item[1]
                    uid = _parse_uid(meta)
                    if uid is None or not isinstance(raw, bytes):
                        continue
                    messages.append(
                        FetchedMessage(
                            provider_message_id=str(uid),
                            raw=raw,
                            folder=self.mailbox,
                        )
                    )

                # Advance the cursor only for UIDs whose bytes we received.
                if messages:
                    highest = max(int(m.provider_message_id) for m in messages)
                    cursor = {"uidvalidity": uidvalidity, "last_uid": highest}
                yield messages, dict(cursor)
        finally:
            try:
                client.logout()
            except Exception:
                pass


# Optional: XOAUTH2 login for Gmail/Outlook IMAP with an access token.
def authenticate_xoauth2(client: imaplib.IMAP4_SSL, username: str, token: str) -> None:
    auth_string = f"user={username}\x01auth=Bearer {token}\x01\x01"
    client.authenticate("XOAUTH2", lambda _: auth_string.encode())
```

### 8.4 Wiring it into sync

The sync service decrypts credentials, builds the connector, iterates batches, calls `ingest_raw_message` per fetched message, and after each batch checkpoint persists the cursor. That loop is shared by all three connectors; it's written out in [Part 9](#12-part-9--sync-jobs-scheduling-and-locking). For IMAP, after processing a batch, update `connection.cursor = new_cursor` and commit. If the process dies mid-batch, the cursor still points before the batch: messages are re-fetched and deduped by provider UID / sha256.

### 8.5 Practical notes

- **SSRF:** `host` comes from the user. Block link-local/metadata addresses (`169.254.169.254`), `127.0.0.0/8`, private ranges, and internal Compose service hostnames unless you explicitly allow them. In production, egress from the backend should not be able to reach Postgres/Redis/RabbitMQ either (Docker network segmentation), but validate the hostname anyway.
- **TLS:** don't add an "ignore certificate errors" switch to shared code. For local test servers, use a self-signed cert and pass a custom `ssl_context` only in tests.
- **Timeouts:** pass `timeout=` to `IMAP4_SSL`; otherwise a hung server can pin a worker forever.
- **Date filters:** for large mailboxes, `UID SEARCH SINCE 01-Jan-2024` can shrink the initial import. Map it to `config["since"]`.
- **Testing:** Mailpit does not speak IMAP. Unit-test with a mocked `IMAP4_SSL` (inject a factory), and for a real integration test run a disposable IMAP server such as GreenMail or Dovecot in a test Compose profile. Seed it with a couple of messages over SMTP, then run your connector against it.

---

## 9. Part 6 — Shared OAuth2 machinery

Gmail and Outlook follow the same authorization-code + PKCE pattern. Put the shared pieces in `backend/app/ingestion/oauth.py` so provider modules only define URLs, scopes, and token handling differences.

### 9.1 State and PKCE with Redis

The OAuth `state` must be unguessable, single-use, and expire quickly. Store the verifier server-side in Redis (already available via `redis_url()`), not in a signed cookie, so the callback can retrieve the PKCE `code_verifier` and connection metadata.

```python
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass

import redis
from email_forensics_kit import redis_url

STATE_TTL_SECONDS = 600


def _redis() -> redis.Redis:
    return redis.Redis.from_url(redis_url(), decode_responses=True)


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return verifier, challenge


def save_oauth_state(payload: dict) -> tuple[str, str]:
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(32)
    record = {**payload, "code_verifier": verifier}
    _redis().setex(f"oauth:state:{state}", STATE_TTL_SECONDS, json.dumps(record))
    return state, challenge


def pop_oauth_state(state: str) -> dict | None:
    key = f"oauth:state:{state}"
    raw = _redis().get(key)
    if raw is None:
        return None
    _redis().delete(key)  # single use
    return json.loads(raw)
```

### 9.2 Provider interface

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from email_forensics_kit import env_or_file


@dataclass(slots=True)
class OAuthProvider:
    name: str
    authorize_url: str
    token_url: str
    scopes: list[str]
    client_id_env: str
    client_secret_env: str

    def client_id(self) -> str:
        value = env_or_file(self.client_id_env)
        if not value:
            raise RuntimeError(f"{self.client_id_env} is not configured")
        return value

    def client_secret(self) -> str:
        value = env_or_file(self.client_secret_env)
        if not value:
            raise RuntimeError(f"{self.client_secret_env} is not configured")
        return value

    def build_authorize_url(self, *, redirect_uri: str, state: str, challenge: str) -> str:
        params = {
            "client_id": self.client_id(),
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{self.authorize_url}?{urlencode(params)}"

    def exchange_code(self, *, code: str, redirect_uri: str, verifier: str) -> dict:
        response = httpx.post(
            self.token_url,
            data={
                "client_id": self.client_id(),
                "client_secret": self.client_secret(),
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def refresh(self, *, refresh_token: str) -> dict:
        response = httpx.post(
            self.token_url,
            data={
                "client_id": self.client_id(),
                "client_secret": self.client_secret(),
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=30,
        )
        response.raise_for_status()
        return response.json()
```

### 9.3 Token storage model

Store one encrypted JSON blob per connection in `encrypted_secrets`:

```json
{
  "access_token": "...",
  "refresh_token": "...",
  "expires_at": 1730000000,
  "scopes": ["..."],
  "token_type": "Bearer"
}
```

For IMAP store `{"username": "...", "password": "..."}` in the same field — the rest of the app only calls `decrypt_json(connection.encrypted_secrets)`.

Rules:

- Access tokens are short-lived (about an hour). Refresh when `expires_at - now < 300` seconds.
- **Always persist a refresh response's `refresh_token` if present.** Microsoft rotates refresh tokens on every refresh; if you ignore the new one, a later refresh fails. Use a database row lock (`SELECT ... FOR UPDATE`) or a Redis per-connection lock around refresh so two workers don't race and invalidate each other.
- If the token endpoint returns `invalid_grant` / `AADSTS70000`-style errors, mark `connection.status = "needs_reauth"`, clear the tokens, and stop scheduling syncs for it. Surface that status in the API so the UI can prompt reconnection.
- Never log request bodies for token endpoints or the `Authorization` headers. Write a helper that redacts `access_token`, `refresh_token`, `id_token`, `code`, `client_secret`.
- Optional: register the OAuth `state` record with `provider`, `code_verifier`, `investigation_id`, `display_name`, and `redirect_uri` so the callback is stateless beyond Redis.

### 9.4 Authorize + callback routes

`backend/app/routes/oauth.py` pattern:

```python
@router.get("/oauth/{provider}/authorize")
def oauth_authorize(provider: str, investigation_id: str, display_name: str):
    cfg = PROVIDERS[provider]  # ConfigError/404 for unknown provider
    redirect_uri = callback_uri(provider)
    state, challenge = save_oauth_state(
        {
            "provider": provider,
            "investigation_id": investigation_id,
            "display_name": display_name,
            "redirect_uri": redirect_uri,
        }
    )
    return {"authorize_url": cfg.build_authorize_url(
        redirect_uri=redirect_uri, state=state, challenge=challenge
    )}


@router.get("/oauth/{provider}/callback")
def oauth_callback(provider: str, code: str, state: str, db: Session = Depends(get_db)):
    record = pop_oauth_state(state)
    if not record or record.get("provider") != provider:
        raise HTTPException(400, "invalid or expired state")
    cfg = PROVIDERS[provider]
    tokens = cfg.exchange_code(
        code=code,
        redirect_uri=record["redirect_uri"],
        verifier=record["code_verifier"],
    )
    email_address = fetch_account_email(provider, tokens["access_token"])
    connection = create_oauth_connection(
        db,
        provider=provider,
        display_name=record["display_name"],
        investigation_id=record["investigation_id"],
        email_address=email_address,
        tokens=tokens,
    )
    return {"connection_id": connection.id, "email_address": email_address}
```

`fetch_account_email` differs per provider (Gmail profile endpoint, Graph `/me`). `create_oauth_connection` normalizes `expires_in` (seconds) into an absolute `expires_at` epoch and encrypts the JSON with `encrypt_json`. In a real frontend flow, redirect back to the UI instead of returning JSON; returning JSON keeps this API-first and easy to test with `curl`/Insomnia.

Callback URI config: build from an env var so dev and prod can differ without code changes, for example `GMAIL_REDIRECT_URI` and `OUTLOOK_REDIRECT_URI`, or derive from `PUBLIC_API_URL + path`. Register the exact same URL in Google Cloud / Azure.

---

## 10. Part 7 — The Gmail connector

### 10.1 Google Cloud setup (from zero)

1. Create a Google Cloud project (free).
2. **APIs & Services → Library → Gmail API → Enable.**
3. **OAuth consent screen:**
   - User type: **External**.
   - While developing/testing, keep the app in **Testing** and add your Google account(s) under **Test users**. For a personal/internal tool that's enough. Publishing publicly with `gmail.readonly` requires Google's restricted-scope verification — avoid that unless you really need public users.
   - Add scopes `.../auth/gmail.readonly`, `openid`, `email`.
4. **Credentials → Create credentials → OAuth client ID → Web application.**
   - Authorized redirect URI: `https://<api-domain>/api/v1/oauth/gmail/callback`
   - (For local testing, also add `http://localhost:<port>/...` if using a local callback; otherwise test on the VPS domain.)
5. Copy the **Client ID** and **Client secret**.

Configuration:

| Variable | Dev (.env) | Prod |
| --- | --- | --- |
| `GOOGLE_CLIENT_ID` | client id | same (non-secret env) |
| `GOOGLE_CLIENT_SECRET` / `GOOGLE_CLIENT_SECRET_FILE` | secret | Docker secret `/run/secrets/google_client_secret` |
| `GMAIL_REDIRECT_URI` | `http://api.localhost:8080/api/v1/oauth/gmail/callback` (or VPS URL) | `https://<api-domain>/api/v1/oauth/gmail/callback` |

Add the secret to `secrets/README.md` as operator-supplied, and mount it in `docker-compose.prod.yml` on the backend services that need it. In dev, add to `.env.example` (empty placeholders) and `.env`.

### 10.2 Provider definition

```python
GMAIL_PROVIDER = OAuthProvider(
    name="gmail",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    scopes=[
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.readonly",
    ],
    client_id_env="GOOGLE_CLIENT_ID",
    client_secret_env="GOOGLE_CLIENT_SECRET",
)
```

Gmail differences from the shared authorize URL builder: add an
`extra_authorize_params: dict[str, str]` field to `OAuthProvider` (merged into
the query string in `build_authorize_url`) and populate it for Gmail:

```python
extra_authorize_params={
    "access_type": "offline",
    "prompt": "consent",           # ensures a refresh_token is returned
    "include_granted_scopes": "true",
}
```

`prompt=consent` is important: without it, a second authorization may return no `refresh_token`, and your stored connection can't refresh after the first hour.

### 10.3 API calls you need

All calls send `Authorization: Bearer <access_token>`.

| Purpose | Request |
| --- | --- |
| Profile (email, initial history id) | `GET https://gmail.googleapis.com/gmail/v1/users/me/profile` |
| List message ids | `GET .../users/me/messages?labelIds=INBOX&maxResults=500&pageToken=...` |
| Fetch raw RFC 822 | `GET .../users/me/messages/{id}?format=raw` |
| Incremental changes | `GET .../users/me/history?startHistoryId=...&historyTypes=messageAdded&labelId=INBOX` |

Raw message decoding:

```python
import base64

def decode_gmail_raw(encoded: str) -> bytes:
    # Gmail returns base64url without padding sometimes.
    padded = encoded + "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))
```

### 10.4 Initial sync without missing new mail

Subtle race: if you capture the `historyId` *after* listing, messages arriving during the listing might not show up in the next history query. Capture `historyId` from `/profile` **before** listing, page through the list, import every message, and only then save `{"history_id": captured}` as the cursor. Any message that arrived during the initial listing will appear in the next incremental history call after the captured id (dedupe handles overlap).

### 10.5 Connector sketch

```python
class GmailConnector:
    def __init__(self, access_token: str, *, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=30)
        self.client.headers["Authorization"] = f"Bearer {access_token}"

    def profile(self) -> dict:
        r = self.client.get("https://gmail.googleapis.com/gmail/v1/users/me/profile")
        r.raise_for_status()
        return r.json()

    def fetch_batches(self, cursor: dict) -> Iterator[tuple[list[FetchedMessage], dict]]:
        if not cursor.get("history_id"):
            yield from self._initial_sync()
            return
        yield from self._incremental_sync(cursor["history_id"])

    def _initial_sync(self) -> Iterator[tuple[list[FetchedMessage], dict]]:
        history_id = str(self.profile()["historyId"])
        page_token: str | None = None
        batch: list[FetchedMessage] = []

        while True:
            params = {"labelIds": "INBOX", "maxResults": 100}
            if page_token:
                params["pageToken"] = page_token
            r = self.client.get(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages",
                params=params,
            )
            if r.status_code == 429 or r.status_code >= 500:
                r.raise_for_status()  # caller retries with backoff
            r.raise_for_status()
            body = r.json()
            for item in body.get("messages", []):
                batch.append(self._fetch_message(item["id"], folder="INBOX"))
                if len(batch) >= 20:
                    yield batch, {"history_id": history_id}
                    batch = []
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        yield batch, {"history_id": history_id}

    def _incremental_sync(self, start_history_id: str) -> Iterator[tuple[list[FetchedMessage], dict]]:
        page_token: str | None = None
        new_history_id = start_history_id
        seen: set[str] = set()
        batch: list[FetchedMessage] = []

        while True:
            params = {
                "startHistoryId": start_history_id,
                "historyTypes": "messageAdded",
                "labelId": "INBOX",
                "maxResults": 100,
            }
            if page_token:
                params["pageToken"] = page_token
            r = self.client.get(
                "https://gmail.googleapis.com/gmail/v1/users/me/history",
                params=params,
            )
            if r.status_code == 404:
                # History id too old/expired: full resync from scratch.
                yield [], {}
                return
            r.raise_for_status()
            body = r.json()
            new_history_id = str(body.get("historyId", new_history_id))
            for record in body.get("history", []):
                for added in record.get("messagesAdded", []):
                    message = added["message"]
                    mid = message["id"]
                    if mid in seen:
                        continue
                    seen.add(mid)
                    batch.append(self._fetch_message(mid, folder="INBOX"))
                    if len(batch) >= 20:
                        yield batch, {"history_id": new_history_id}
                        batch = []
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        yield batch, {"history_id": new_history_id}

    def _fetch_message(self, message_id: str, *, folder: str) -> FetchedMessage:
        r = self.client.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
            params={"format": "raw"},
        )
        r.raise_for_status()
        data = r.json()
        return FetchedMessage(
            provider_message_id=message_id,
            raw=decode_gmail_raw(data["raw"]),
            folder=folder,
        )
```

Handling the 404 "history too old" case properly: reset `connection.cursor = {}` and run an initial sync (you can represent that by yielding a sentinel or returning a metadata flag to the sync service; simplest is to have `fetch_batches` detect that and internally fall back to `_initial_sync()` with dedupe absorbing overlaps). Also call `raise_for_status()` for 401/403 so the sync service can mark `needs_reauth` when refresh fails.

Operational notes:

- Gmail API quotas are per-project and per-user (default order of ~250 quota units/user/second; `messages.get` costs 5 units). Batches of 20–50 with small delays are plenty for a single user; honor 429 `Retry-After`.
- Optional optimization: Gmail `batch` endpoint, but simple sequential fetching is fine for a learning build and easier to reason about.
- Deduplication: message IDs are stable for Gmail; the unique constraint covers re-fetch after crashes.

---

## 11. Part 8 — The Outlook.com connector

Scope locked in earlier discussion: **personal Microsoft accounts only, signed-in user only (delegated), Inbox only.**

### 11.1 Azure app registration (from zero)

1. Go to the **Microsoft Entra admin center → App registrations → New registration**.
   - Name: anything (e.g. `email-forensics-import`).
   - **Supported account types: Personal Microsoft accounts only.**
   - Redirect URI: platform **Web**, URI `https://<api-domain>/api/v1/oauth/outlook/callback`.
2. **Certificates & secrets → Client secrets → New client secret.** Copy the secret value immediately; you can't view it later.
3. **API permissions → Add a permission → Microsoft Graph → Delegated permissions:**
   - `Mail.Read`
   - `User.Read`
   - (`offline_access`, `openid`, `profile` are requested in the authorization request; you can also add them here if you want them visible in the portal.)
4. No admin consent is needed for personal accounts; the user consents on first login.
5. Note the **Application (client) ID**.

Because the app is personal-accounts-only, use the `consumers` authority:

```text
Authorize: https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize
Token:     https://login.microsoftonline.com/consumers/oauth2/v2.0/token
```

Configuration:

| Variable | Dev | Prod |
| --- | --- | --- |
| `OUTLOOK_CLIENT_ID` | app client id | same |
| `OUTLOOK_CLIENT_SECRET` / `OUTLOOK_CLIENT_SECRET_FILE` | secret | Docker secret |
| `OUTLOOK_REDIRECT_URI` | callback URL | `https://<api-domain>/api/v1/oauth/outlook/callback` |

### 11.2 Provider definition

```python
OUTLOOK_PROVIDER = OAuthProvider(
    name="outlook",
    authorize_url="https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize",
    token_url="https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
    scopes=[
        "offline_access",
        "openid",
        "profile",
        "https://graph.microsoft.com/Mail.Read",
        "https://graph.microsoft.com/User.Read",
    ],
    client_id_env="OUTLOOK_CLIENT_ID",
    client_secret_env="OUTLOOK_CLIENT_SECRET",
)
```

`offline_access` is what gets you a refresh token. Microsoft's token endpoint returns `expires_in` seconds and usually a **new** `refresh_token` on every refresh — persist it (see Part 6).

### 11.3 Account email

```python
r = httpx.get(
    "https://graph.microsoft.com/v1.0/me",
    headers={"Authorization": f"Bearer {access_token}"},
)
email = r.json().get("mail") or r.json().get("userPrincipalName")
```

### 11.4 Graph calls you need (Inbox only)

Send on every Graph request:

```text
Authorization: Bearer <access_token>
Prefer: IdType="ImmutableId"
```

Using immutable IDs keeps a message's Graph `id` stable if it's moved. If a personal account ever fails to honor it, our dedupe does not depend on it — we also store `internetMessageId` and `sha256(raw)`.

| Purpose | Request |
| --- | --- |
| Inbox delta (initial + incremental) | `GET https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$select=id,internetMessageId,receivedDateTime,subject&$top=100` |
| Raw MIME for a message | `GET https://graph.microsoft.com/v1.0/me/messages/{id}/$value` |
| Account email | `GET https://graph.microsoft.com/v1.0/me` |

Delta sync semantics:

- First call without a `deltaLink` returns the current inbox messages (in pages) and ends with `@odata.deltaLink`.
- Follow `@odata.nextLink` until there is no next link, collect message IDs, and only then save the final `@odata.deltaLink` as `cursor = {"delta_link": "..."}`.
- On later syncs, call the stored `deltaLink` directly. Response pages contain new messages; deleted items appear as entries with `@odata.removed` — skip those (forensic copies are kept).
- If a `deltaLink` has expired, Graph returns `410 Gone` (or an error with code `syncStateNotFound` / `resyncRequired`). Clear the cursor and start a fresh delta query; dedupe absorbs everything you've already imported.

### 11.5 Connector sketch

```python
GRAPH = "https://graph.microsoft.com/v1.0"


class OutlookConnector:
    def __init__(self, access_token: str, *, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=30)
        self.client.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Prefer": 'IdType="ImmutableId"',
            }
        )

    def fetch_batches(self, cursor: dict) -> Iterator[tuple[list[FetchedMessage], dict]]:
        url = cursor.get("delta_link") or (
            f"{GRAPH}/me/mailFolders/inbox/messages/delta"
            "?$select=id,internetMessageId,receivedDateTime,subject&$top=100"
        )
        delta_link = cursor.get("delta_link")
        batch: list[FetchedMessage] = []

        while url:
            r = self.client.get(url)
            if r.status_code == 410:
                # Expired delta state: signal full resync to the sync service.
                # The sync service will clear the cursor and call us again.
                raise DeltaExpired()
            r.raise_for_status()
            body = r.json()

            for item in body.get("value", []):
                if "@removed" in item:
                    continue
                message_id = item["id"]
                batch.append(self._fetch_raw(message_id, item))
                if len(batch) >= 20:
                    # Don't checkpoint the delta link mid-pagination; use a page marker.
                    yield batch, {"delta_link": delta_link} if delta_link else {}
                    batch = []

            next_link = body.get("@odata.nextLink")
            if next_link:
                url = next_link
            else:
                delta_link = body.get("@odata.deltaLink")
                url = None

        yield batch, {"delta_link": delta_link} if delta_link else {}

    def _fetch_raw(self, message_id: str, item: dict) -> FetchedMessage:
        r = self.client.get(f"{GRAPH}/me/messages/{message_id}/$value")
        r.raise_for_status()
        received_at = None
        raw_dt = item.get("receivedDateTime")
        if raw_dt:
            from datetime import datetime
            received_at = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
        return FetchedMessage(
            provider_message_id=message_id,
            internet_message_id=item.get("internetMessageId"),
            raw=r.content,
            folder="inbox",
            received_at=received_at,
        )
```

Two correctness details for the sync loop:

1. **Cursor checkpointing mid-pagination.** The `deltaLink` is only known at the end. If you persist `{"delta_link": old_link}` mid-way, a crash re-runs the same delta and dedupe makes it harmless (at-least-once). If you persist `{}` mid-way, a crash would trigger a full resync — still correct, just more work. Choose whichever is simpler; both are safe because ingestion is idempotent. Never persist a `nextLink` as the cursor (it expires and isn't a sync state).
2. **410 during pagination** needs the sync service to clear the cursor and start over. Define a small `DeltaExpired` exception and handle it in the sync loop (retry once from empty cursor; guard against infinite loops with a retry counter).

### 11.6 Outlook notes

- Throttling returns `429` (or `503`) with `Retry-After`; pause that amount before retrying. Mailbox concurrency limits also apply to a single user, so don't parallelize fetches per mailbox too aggressively.
- The `$filter` restrictions on delta are picky — don't add `$filter` unless you need it and verify it's supported for `/delta`. Inbox-only is already a small enough set.
- Basic auth / app passwords for Outlook.com IMAP/SMTP are deprecated; don't offer a password path for Outlook. Graph is the integration.

---

## 12. Part 9 — Sync jobs, scheduling, and locking

### 12.1 Connections API

Add to `backend/app/routes/connections.py`:

- `POST /api/v1/connections` — create an IMAP connection from `provider`, `display_name`, `investigation_id`, `config`, `credentials`. Encrypt `credentials`; never accept or return raw secrets elsewhere.
- `GET /api/v1/connections` — list without `encrypted_secrets`.
- `DELETE /api/v1/connections/{id}` — delete connection (and for OAuth providers, optionally call provider revoke endpoint / discard tokens). Keep imported evidence unless explicitly requested otherwise.
- `POST /api/v1/connections/{id}/sync` — body `{"investigation_id": "..."}`; creates an `ImportJob(status="queued")` and enqueues `orchestration.sync_connection.delay(job_id)`; returns the job.
- `GET /api/v1/import-jobs/{job_id}` — status, counters, error.

### 12.2 Sync orchestration

`backend/app/ingestion/sync.py` (called from a Celery task):

```python
import time
from sqlalchemy import select

from app.crypto import decrypt_json, encrypt_json
from app.models import ImportJob, ImportedMessage, MailboxConnection
from app.ingestion.imap import ImapConnector
from app.ingestion.gmail import GmailConnector
from app.ingestion.outlook import OutlookConnector, DeltaExpired
from app.ingestion.service import ingest_raw_message


def build_connector(connection: MailboxConnection):
    secrets = decrypt_json(connection.encrypted_secrets)
    if connection.provider == "imap":
        return ImapConnector(
            host=connection.config["host"],
            port=int(connection.config.get("port", 993)),
            username=secrets["username"],
            password=secrets["password"],
            mailbox=connection.config.get("mailbox", "INBOX"),
        )
    access_token = ensure_access_token(connection, secrets)  # refreshes if expiring
    if connection.provider == "gmail":
        return GmailConnector(access_token)
    if connection.provider == "outlook":
        return OutlookConnector(access_token)
    raise ValueError(f"unsupported provider {connection.provider}")
```

The heart of the loop:

```python
def process_batch(session, connection, investigation_id, batch, cursor, stats):
    for fetched in batch:
        row, created = ingest_raw_message(
            session,
            investigation_id=investigation_id,
            raw=fetched.raw,
            connection_id=connection.id,
            provider_message_id=fetched.provider_message_id,
            internet_message_id=fetched.internet_message_id,
            folder=fetched.folder,
            received_at=fetched.received_at,
        )
        stats["imported" if created else "skipped"] += 1

    # Cursor is saved only after every message in the batch is committed.
    connection.cursor = cursor
    session.commit()
```

Job wrapper behavior:

- Set `ImportJob.status = "running"`, `started_at`.
- Acquire a per-connection Redis lock (`SET lock:sync:<connection_id> <token> NX EX 1800`) before syncing; if not acquired, skip (another worker is already syncing that mailbox).
- Build the connector and iterate batches. On success: `connection.last_synced_at = now()`, `connection.status = "active"`, update job counters, `status = "succeeded"`, `finished_at`.
- On OAuth refresh failure (`invalid_grant`): `connection.status = "needs_reauth"`, job `failed` with a clear error message (no tokens in it!).
- On transient errors (429/5xx/network): raise so Celery can retry with backoff (configure `autoretry_for`, `retry_backoff`, `max_retries` on the task). Cursor checkpointing means a retry resumes from the last committed batch.
- On `DeltaExpired`: clear `connection.cursor`, commit, run a fresh initial delta once.
- Release the Redis lock in a `finally`.

### 12.3 Scheduled incremental sync (Celery beat)

`backend-orchestrator` already runs with `--beat`. Add to `backend/app/worker.py`:

```python
from celery.schedules import crontab

celery_app.conf.beat_schedule = {
    "sync-mailboxes-every-15-minutes": {
        "task": "orchestration.sync_all_connections",
        "schedule": 900.0,
    },
}


@celery_app.task(name="orchestration.sync_all_connections")
def sync_all_connections() -> None:
    with SessionLocal() as session:
        connections = session.scalars(
            select(MailboxConnection).where(
                MailboxConnection.status == "active",
                MailboxConnection.investigation_id.is_not(None),
            )
        ).all()
        for connection in connections:
            job = ImportJob(
                connection_id=connection.id,
                investigation_id=connection.investigation_id,
                mode="incremental",
                status="queued",
            )
            session.add(job)
            session.commit()
            sync_connection.delay(job.id)
```

`sync_connection` is the task that calls `process_batch` above. Because the existing `backend-orchestrator` Consumes `orchestration`, this works without adding a new queue. If imports get heavy, create a dedicated `ingestion` queue and a Compose worker consuming `-Q ingestion`, and route the sync task there. A sync of one mailbox could take minutes; keep worker concurrency/beat in mind so the beat tick isn't starved.

For manual testing, skip waiting 15 minutes:

```bash
docker compose exec backend-orchestrator python -c "
from app.worker import sync_all_connections
sync_all_connections.delay()
"
```

### 12.4 Access token refresh helper

Pseudo-code for `ensure_access_token`:

```python
def ensure_access_token(connection, secrets, session):
    if secrets.get("expires_at", 0) > time.time() + 300:
        return secrets["access_token"]

    provider = PROVIDERS[connection.provider]
    # Re-read while holding a DB lock to prevent concurrent refresh races.
    # SELECT ... FOR UPDATE on connection row, decrypt fresh secrets, recheck expiry.
    try:
        refreshed = provider.refresh(refresh_token=secrets["refresh_token"])
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (400, 401):
            connection.status = "needs_reauth"
            session.commit()
        raise

    secrets["access_token"] = refreshed["access_token"]
    secrets["expires_at"] = time.time() + int(refreshed.get("expires_in", 3600))
    if refreshed.get("refresh_token"):
        secrets["refresh_token"] = refreshed["refresh_token"]  # rotation!
    connection.encrypted_secrets = encrypt_json(secrets)
    session.commit()
    return secrets["access_token"]
```

Simplest correct approach for a single-user learning build: acquire the Redis per-connection lock, then re-read the connection from the database, check expiry, refresh, write back, commit. That avoids implementing `SELECT FOR UPDATE` plumbing in the helper.

---

## 13. Part 10 — Testing

### 13.1 Pure unit tests (no network)

- `crypto.encrypt_json` → `decrypt_json` roundtrip; wrong key raises.
- `sha256_hex` / `raw_message_key`.
- IMAP batch/cursor logic with a fake `IMAP4_SSL` class that returns canned SEARCH/FETCH responses (including `UIDVALIDITY` change, empty mailbox, and `*` returning an old UID).
- OAuth URL builder includes PKCE challenge, state, scopes, redirect URI; state is single-use and expires.
- Gmail/Graph connectors with `httpx.MockTransport`:
  - Gmail initial pagination + captured `historyId`.
  - Gmail incremental `history` with duplicates and a 404 expired-history fallback.
  - Outlook delta pagination (`@odata.nextLink`), `@odata.removed` skipped, `deltaLink` checkpointed, 410 triggers `DeltaExpired`.
  - Verify the `Prefer: IdType="ImmutableId"` header is sent.
- Routing: assert backend publishes parse signatures to queue `runner_email`.

Example connector test setup:

```python
def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_outlook_skips_removed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/delta"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"id": "m1", "internetMessageId": "<a@x>", "receivedDateTime": "2026-01-01T00:00:00Z"},
                        {"id": "m2", "@removed": {"reason": "deleted"}},
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/.../delta?$deltatoken=1",
                },
            )
        if request.url.path.endswith("/m1/$value"):
            return httpx.Response(200, content=b"From: a@example.com\r\nSubject: hi\r\n\r\nbody")
        raise AssertionError(f"unexpected request {request.url}")

    connector = OutlookConnector("token", client=make_client(handler))
    batches = list(connector.fetch_batches({}))
    messages = [m for batch, _ in batches for m in batch]
    assert [m.provider_message_id for m in messages] == ["m1"]
    assert batches[-1][1]["delta_link"].endswith("deltatoken=1")
```

### 13.2 Integration tests against the Compose stack

- Upload test: POST a fixture `.eml` to the API, poll until `parse_status == "parsed"`, assert subject/from extracted and object exists in MinIO via `get_raw_message`.
- Dedupe test: same upload twice → one row, second returns `created: false`.
- IMAP: run a disposable GreenMail/Dovecot container, deliver two messages over SMTP, run the connector twice, assert the second sync imports 0 new rows.
- Run the repo's existing suite after changes:

```bash
uv run pytest
```

Remember `tests/test_services_smoke.py` imports every service's `app.main`, `app.service`, `app.servicer`, and `app.worker` in isolated subprocesses. Adding `app.worker` imports of DB/storage means that smoke test will instantiate the Celery app and set `SessionLocal` engine (lazy connection, so no DB needed unless a task runs). Keep module top-level code free of DB connections/storage calls to keep smoke tests fast and offline. If your `db.py` calls `create_engine` at import time with defaults, that's fine (no connection until used), but avoid reading required secrets at import time.

---

## 14. Part 11 — Operations and troubleshooting

### Deployment checklist (VPS / prod)

- [ ] Apply migrations during deploy: `docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm backend-api -m app.migrate upgrade head`.
- [ ] Rebuild backend images after dependency/code changes (`docker compose ... up -d --build backend-api backend-orchestrator runner-email` — runner-email needs rebuild because service_kit gained `minio`).
- [ ] Add `google_client_secret`, `outlook_client_secret`, `token_encryption_key`, `api_key` to `secrets/` (mode 600), document them in `secrets/README.md`, mount them in `docker-compose.prod.yml`, and inject `*_FILE` env vars for `backend-api` and `backend-orchestrator`.
- [ ] Add non-secret `GOOGLE_CLIENT_ID`, `OUTLOOK_CLIENT_ID`, redirect URIs to `.env.prod` / Compose.
- [ ] Register the exact `https://<api-domain>/api/v1/oauth/...` callback URLs in Google Cloud and Azure.
- [ ] Ensure `app` network egress allows outbound HTTPS to `gmail.googleapis.com`, `oauth2.googleapis.com`, `graph.microsoft.com`, `login.microsoftonline.com`, and IMAP hosts.
- [ ] Keep `runner-email` consuming `runner_email`; keep `backend-orchestrator` consuming `orchestration` and running beat.
- [ ] Back up Postgres and MinIO together; the raw `.eml` files are the evidence.

### Troubleshooting table

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Upload returns 202 but `parse_status` stays `pending` | Parse task published to wrong queue, or runner-email down | Check `queue="runner_email"` on the signature; check `docker compose logs runner-email` |
| `runner_email.parse_email_object` task unknown | runner-email image not rebuilt after adding task | Rebuild runner-email |
| `invalid_grant` on Gmail refresh | User revoked access, app in Testing without user, or refresh token missing (`prompt=consent` wasn't sent) | Mark connection `needs_reauth`; re-authorize; verify `access_type=offline` + `prompt=consent` |
| Gmail callback `redirect_uri_mismatch` | Registered URI differs from the one in the authorize request | Match scheme/host/path exactly |
| Outlook token refresh stops after a while | Refresh token rotation not persisted | Save `refresh_token` from every refresh response atomically |
| Graph 401/403 | Wrong authority (`common` vs `consumers`), missing `Mail.Read`, or expired token not refreshed | Use `consumers`, delegated `Mail.Read`, check `expires_at` logic |
| Graph 429 / 503 | Throttling / mailbox concurrency | Honor `Retry-After`, retry with backoff, reduce parallelism |
| Graph 410 on delta | `deltaLink` expired | Clear cursor and rerun full delta |
| IMAP search returns last message every time | `UID <n>:*` includes the highest UID even if `<n` | Filter returned UIDs to `> last_uid` |
| IMAP messages duplicated or missing after server-side rebuild | `UIDVALIDITY` changed | Compare stored `uidvalidity`; reset cursor and resync |
| Gmail history 404 | `startHistoryId` too old | Full resync, dedupe protects |
| `Stored secret cannot be decrypted` | `APP_SECRET_KEY` / `TOKEN_ENCRYPTION_KEY` changed | Restore previous key or have users reconnect |
| MinIO `NoSuchBucket` | Bucket not created in a fresh environment | `ensure_bucket()` or `minio-client` service |
| Imported messages have no attachments in `parsed` | `summary()` intentionally drops attachment bytes (raw `.eml` has them) | Later, decode attachments from MinIO raw or call `runner-attachment` |
| Production `python -m app.migrate` says no module | Migration files not packaged | Ensure `migrations/` and `versions/` have `__init__.py` and `app*` package discovery includes them |

### Logging and observability hygiene

- Log connection IDs, provider, message counts, HTTP status, and error codes — never tokens, passwords, raw headers containing auth, or full message bodies.
- Consider adding counters later (`imported_messages_total{provider}`, `import_failures_total{provider,reason}`) via the existing Prometheus stack.
- `connection.status` (`active`, `needs_reauth`, `error`) is the main operational signal; surface it in the API/UI.

---

## 15. Going further

After the core import works, these are the natural next steps:

1. **Forensic fidelity upgrade in the parser.** `runners/email/app/service.py` collapses headers into a lowercase dict, losing duplicate `Received:` order and addressing headers. Extend `ParsedEmail` in `contracts/email_forensics.proto` with an ordered repeated header list (and `message_id`, `date`, `received` chain), regenerate stubs with `./scripts/generate_contracts.sh`, and populate it. Keep the raw `.eml` as the ultimate source.
2. **Attachment analysis.** Parse attachment metadata from raw, store each attachment (or reference byte ranges) and dispatch to `runner-attachment`. The current `summary()` drops bytes for JSON-size reasons; use MinIO keys instead of inlining bytes.
3. **Trigger the existing pipeline.** Once discoveries exist, enqueue `runner-network` on URLs found in bodies and feed findings to analysis/scoring workers.
4. **Push notifications instead of polling.** Gmail `users.watch` via Pub/Sub, Graph `/subscriptions` with a webhook endpoint. Both are more setup than a 15-minute poll and can come later.
5. **Search/indexing.** Store `text_body`/subjects in Postgres full-text search or add a vector column (pgvector is already enabled by `infra/postgres/init/01-extensions.sql`).
6. **Frontend OAuth flow.** Redirect the browser to `authorize_url`, handle the callback by redirecting back to the frontend with a short-lived token/status instead of returning JSON.
7. **Real authentication/authorization.** Replace the shared API key with user accounts and scope connections/investigations per user before exposing this to multiple people.
8. **Export/share.** Download original `.eml` via a backend endpoint that streams from MinIO with proper `Content-Disposition`.

---

## 16. Appendix

### A. Environment variables to add

| Variable | Dev | Prod | Notes |
| --- | --- | --- | --- |
| `API_KEY` | `.env` | secret `api_key` + `API_KEY_FILE` | API auth baseline |
| `TOKEN_ENCRYPTION_KEY` | optional `.env` (defaults to `APP_SECRET_KEY`) | secret `token_encryption_key` | Encrypts stored mailbox tokens; back it up |
| `MINIO_RAW_BUCKET` | optional, default `email-forensics` | same | Existing bucket works |
| `GOOGLE_CLIENT_ID` | `.env` | `.env.prod` / compose env | Non-secret |
| `GOOGLE_CLIENT_SECRET` / `_FILE` | `.env` (dev only) | `/run/secrets/google_client_secret` | Copy from Google Cloud |
| `GMAIL_REDIRECT_URI` | dev callback URL | `https://<api-domain>/api/v1/oauth/gmail/callback` | Must match Google config |
| `OUTLOOK_CLIENT_ID` | `.env` | `.env.prod` / compose env | Azure app client ID |
| `OUTLOOK_CLIENT_SECRET` / `_FILE` | `.env` | `/run/secrets/outlook_client_secret` | Azure client secret value |
| `OUTLOOK_REDIRECT_URI` | dev callback URL | `https://<api-domain>/api/v1/oauth/outlook/callback` | Must match Azure redirect URI |

Add the `*_FILE` variants to the backend services' `secrets:` list and environment in `docker-compose.prod.yml`; `env_or_file` handles resolution for both.

### B. API surface

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/investigations/{id}/emails` | Upload `.eml` (multipart `file`) |
| `GET` | `/api/v1/investigations/{id}/emails` | List imported messages + status |
| `POST` | `/api/v1/connections` | Create IMAP connection (encrypted credentials) |
| `GET` | `/api/v1/connections` | List connections (no secrets) |
| `DELETE` | `/api/v1/connections/{id}` | Delete connection |
| `GET` | `/api/v1/oauth/{provider}/authorize` | Get provider `authorize_url` (providers: `gmail`, `outlook`) |
| `GET` | `/api/v1/oauth/{provider}/callback` | OAuth callback (code, state) |
| `POST` | `/api/v1/connections/{id}/sync` | Start import job |
| `GET` | `/api/v1/import-jobs/{id}` | Job status and counters |

### C. Schema at a glance

- **`mailbox_connections`** — one connected mailbox/account. `provider`, non-secret `config`, encrypted `encrypted_secrets`, JSON `cursor`, `status`, `investigation_id`.
- **`import_jobs`** — one sync attempt. `connection_id`, `investigation_id`, `mode`, `status`, counters, `error`, timestamps.
- **`imported_messages`** — one raw email (deduped). `sha256`, `minio_key`, `provider_message_id`, `internet_message_id`, `folder`, `received_at`, parsed metadata (`subject`, `from_address`, `parsed` JSONB), `parse_status`.

### D. Protocol cheat sheet

| Provider | Protocol | Auth | Sync cursor | Raw fetch |
| --- | --- | --- | --- | --- |
| Generic IMAP | IMAP over TLS (993) | username/password (or XOAUTH2) | `{uidvalidity, last_uid}` | `UID FETCH ... (UID BODY.PEEK[])` |
| Gmail | Gmail REST API | OAuth2 (`gmail.readonly`), `access_type=offline` | `{history_id}` | `messages.get?format=raw` |
| Outlook.com | Microsoft Graph | OAuth2 (`consumers`, `Mail.Read`, `offline_access`) | `{delta_link}` | `messages/{id}/$value` |
| Inbound SMTP (future) | SMTP delivery | server rules / webhook | n/a | received at delivery |

Happy building. Each part is independently shippable: if you only finish Parts 1–4 you already have a working `.eml` import pipeline; add IMAP, then Gmail, then Outlook one at a time.
