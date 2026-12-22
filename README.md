# Email Forensics

This repository holds the Compose stacks and the Python service skeleton for the Email
Forensics pipeline. FastAPI serves HTTP from `backend/`, Celery workers and runners live under
`services/` and `runners/`, and every gRPC service uses one shared contract:
`contracts/email_forensics.proto`.

Two Compose stacks share the same service names and network topology:

| File | Purpose | Secrets | Custom images |
| --- | --- | --- | --- |
| `docker-compose.yml` | Local development | `.env` / environment variables | `dev` build target on normal base images, source bind mounts for hot reload |
| `docker-compose.prod.yml` | Production | Docker secrets under `/run/secrets` | `prod` / `training` build targets using distroless, slim or Playwright runtimes |

Supporting configuration lives in `infra/`; production secrets live in `secrets/` and are
generated locally.

## Python service skeleton

Each Python service is its own uv project with the same small layout:

- `app/main.py` starts the gRPC server for that service's contract.
- `app/servicer.py` maps the generated protobuf classes to the service logic.
- `app/service.py` holds plain Python logic used by both gRPC and Celery.
- `app/worker.py` defines the Celery app and tasks. Compose runs this entrypoint with
  `-A app.worker:celery_app`.

| Path | Service | Celery queue | gRPC service / default port |
| --- | --- | --- | --- |
| `backend/` | `backend-api` (FastAPI) and `backend-orchestrator` (Celery) | `orchestration` | FastAPI `app.main:app` on `8000` |
| `runners/email/` | `runner-email` | `runner_email` | `EmailRunner` / `50051` |
| `runners/network/` | `runner-network` | `runner_network` | `NetworkRunner` / `50052` |
| `runners/browser/` | `runner-browser` | `runner_browser` | `BrowserRunner` / `50053` |
| `runners/attachment/` | `runner-attachment` | `runner_attachment` | `AttachmentRunner` / `50054` |
| `runners/traffic/` | `runner-traffic` | `runner_traffic` | `TrafficRunner` / `50055` |
| `services/analysis-worker/` | `analysis-worker` | `analysis` | `AnalysisWorker` / `50056` |
| `services/scoring-worker/` | `scoring-worker` | `scoring` | `ScoringWorker` / `50057` |

Shared code lives in two packages:

- `packages/contracts/` — generated stubs exposed as `email_forensics_contracts.pb` and
  `email_forensics_contracts.pb_grpc`. Edit only `contracts/email_forensics.proto`, then run
  `./scripts/generate_contracts.sh`.
- `packages/service_kit/` — `env_or_file` for plain env or Docker secret files, RabbitMQ/Redis
  URL builders, a Celery app factory, and small gRPC server/health helpers.

```bash
uv sync
uv run pytest

# Run the FastAPI backend outside Compose
cd backend && uv sync && uv run uvicorn app.main:app --reload

# Run a service's gRPC entrypoint instead of its Celery worker
cd runners/email && uv sync && uv run python -m app.main

# Rebuild the shared stubs after changing the proto
./scripts/generate_contracts.sh
```

The gRPC servicers currently return stub results, except `runner-email`, which parses MIME
parts, headers, bodies and attachments with the standard library. Celery tasks call the same
`app.service` functions, so replacing a stub updates both entrypoints.

## Mailbox import (Gmail, IMAP, POP3, and `.eml`)

The backend supports read-only Gmail OAuth import, generic IMAP and POP3 imports using
passwords/app passwords, plus direct `.eml` upload for forensic investigations. Raw RFC
822 bytes are stored content-addressed in MinIO, metadata and mailbox connections live in
Postgres (applied with Alembic), and parsing runs through
`runner_email.parse_email_object` → `orchestration.finalize_parsed`. Parsed summaries are
stored back in MinIO at `investigations/<id>/parsed/<sha256>.json` and only tiny status
dicts cross Celery, keeping message bodies out of broker results and worker logs. Postgres
tables are `mailbox_connections`, `import_jobs`, and `imported_messages`.

- **Production target:** `https://forensics.sapython.me`
- **Google OAuth redirect URI:** `https://forensics.sapython.me/api/v1/oauth/gmail/callback`
- **Public routes:** `/health` and `/api/v1/contract`; mailbox/import routes require
  `X-API-Key` (see `backend/app/routes/`). The Gmail OAuth callback relies on single-use
  Redis state because Google's browser redirect cannot send an API key.
- **IMAP/POP3 connection API:** `POST /api/v1/connections` creates a connection from
  `provider`, `display_name`, `investigation_id`, `config` (`host`, optional `port`,
  `security` `ssl`/`starttls`, `batch_size`; IMAP also `mailbox` and optional `since`), and
  `credentials` (`username`, `password`). Credentials are encrypted and redacted from
  responses/validation errors. `POST /api/v1/connections/{id}/sync` works for all providers.
- **Mailbox TLS/SSRF:** IMAP/POP3 are TLS-only with certificate/hostname verification.
  Hosts resolving to loopback/private/link-local/mixed addresses are blocked unless the
  operator sets `MAILBOX_ALLOW_PRIVATE_HOSTS=true` (production:
  `PROD_MAILBOX_ALLOW_PRIVATE_HOSTS=true`). Sockets are pinned to the validated IP.
- **Read-only protocol behavior:** IMAP uses `EXAMINE` + `BODY.PEEK[]` with
  `UIDVALIDITY`/`last_uid` cursors; POP3 uses `UIDL` + `RETR` and never issues `DELE`,
  storing handled UIDLs in the cursor. Active connections sync every 15 minutes.
- **Dependencies/secrets:** `alembic`, `async-timeout`, `cryptography`, `httpx`,
  `python-multipart`, `redis` in `backend`; `minio` in `packages/service_kit`. Production secrets `api_key`,
  `token_encryption_key`, and operator-supplied `google_client_secret` are mounted by
  `docker-compose.prod.yml`; see `secrets/README.md`.
- **Migrations:** `python -m app.migrate upgrade head` in dev, or
  `docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm backend-api -m app.migrate upgrade head`
  in production.
- **Tests:** `uv run pytest` covers crypto, OAuth PKCE/state, Gmail pagination/history/
  fallback/auth handling, token refresh, API-key gating, runner object parsing, IMAP/POP3
  batching/cursors/read-only behavior/auth errors, host SSRF checks, and connection API
  credential redaction.

Full Google Cloud setup, secret population, deployment steps, curl walkthrough, sync
semantics, and troubleshooting for Gmail are in
[`docs/gmail-import-deployment.md`](docs/gmail-import-deployment.md). IMAP/POP3 endpoint
examples, cursor semantics, TLS/SSRF behavior, limitations, and troubleshooting are in
[`docs/imap-pop3-import.md`](docs/imap-pop3-import.md). The longer design walkthrough in
`docs/email-import-guide.md` remains useful background; the implemented connectors use
the conservative cursor checkpointing described in the guides.

## Development

```bash
cp .env.example .env              # existing .env is left as-is
docker compose up -d --build
docker compose --profile training --profile mlops --profile traffic up -d
docker compose --profile tailscale up -d   # needs TAILSCALE_AUTHKEY in .env
```

Only Traefik publishes host ports, bound to `127.0.0.1`. Defaults are `8080` for HTTP and
`8081` for the dashboard; override `TRAEFIK_HTTP_PORT` / `TRAEFIK_DASHBOARD_PORT` in `.env`.
Every other service is reachable only on the Compose networks or through Traefik.

| Service | URL through Traefik |
| --- | --- |
| Frontend (once its Dockerfile exists) | `http://frontend.localhost:8080` |
| Backend API | `http://api.localhost:8080` (try `/health`, `/docs`, `/api/v1/contract`) |
| Traefik dashboard | `http://localhost:8081/dashboard/` |
| Grafana | `http://grafana.localhost:8080` |
| Prometheus / Alertmanager | `http://prometheus.localhost:8080`, `http://alertmanager.localhost:8080` |
| Alloy / cAdvisor | `http://alloy.localhost:8080`, `http://cadvisor.localhost:8080` |
| Flower | `http://flower.localhost:8080` |
| Neo4j Browser | `http://neo4j.localhost:8080` |
| RabbitMQ management | `http://rabbitmq.localhost:8080` |
| MinIO console | `http://minio.localhost:8080` |
| pgAdmin / RedisInsight | `http://pgadmin.localhost:8080`, `http://redisinsight.localhost:8080` |
| Mailpit UI | `http://mailpit.localhost:8080` |
| JupyterLab (profile `training`) | `http://jupyter.localhost:8080` |
| MLflow (profile `mlops`) | `http://mlflow.localhost:8080` |

Database and broker protocols are not published to the host: PostgreSQL `5432`, Redis `6379`,
RabbitMQ AMQP `5672`, Neo4j Bolt `7687`, MinIO S3 `9000`, Mailpit SMTP `1025`, Rspamd, ClamAV,
and the debugpy port `5678` stay on the container networks. Use `docker compose exec` or add a
temporary override file when a host tool needs direct access.

Services talk to each other over Docker networks using service names: backend and workers
connect to `postgres:5432`, `redis:6379`, `rabbitmq:5672`, `minio:9000`, `neo4j:7687`,
`rspamd:11333`, `clamav:3310`, and `otel-collector:4317`. The `data` and `monitoring` networks
are internal; `app` and `edge` are bridge networks so workers can reach the internet and
Traefik can reach proxied UIs.

On rootless Docker, set `DOCKER_SOCK` in `.env` to the user socket, for example
`/run/user/1000/docker.sock`, so Traefik and Alloy can read Docker metadata and logs.

Development defaults for credentials are in `.env.example` (the checked-in `.env` only sets
the PostgreSQL values). `minio-client` creates the `email-forensics` and `mlflow` buckets
and exits.

### Resource limits

Both Compose files cap every service. Development uses the shared `x-res-*` anchors
(`cpus` + `mem_limit`); production uses `deploy.resources.limits` with `cpus`, `memory` and
`pids` per service, so the full stack can run on a small host without any one container
starving the others. The caps are ceilings, not reservations. The defaults are deliberately
conservative:

- Celery workers run with `--concurrency=${WORKER_CONCURRENCY:-1}`. Set
  `WORKER_CONCURRENCY=2` in `.env` / `.env.prod` if you have spare CPU and RAM.
- RabbitMQ has a container-aware memory watermark
  (`infra/rabbitmq/20-limits.conf`), two Erlang schedulers, and longer healthcheck
  startup grace so it is not marked unhealthy while booting on a busy host.
- Neo4j heap/page cache, PostgreSQL buffers, Redis `maxmemory`, MinIO `GOMEMLIMIT`,
  Node `--max-old-space-size`, and OTel Collector memory limiter are all reduced to
  match their container limits.
- The production API defaults to one uvicorn worker (`PROD_API_WORKERS=1`) and optional
  services (`frontend`, `training`, `mlops`, `traffic`, `host-monitoring`) are not started
  unless requested.

Raise a specific ceiling with a Compose override file instead of editing the shared
anchors (use `mem_limit` for dev, or the matching `deploy.resources.limits` entry for
production), for example:

```yaml
services:
  neo4j:
    mem_limit: 3g
```

On a host with more headroom, start only the services you need (for example the
`postgres redis rabbitmq minio backend-api backend-orchestrator runner-email` subset used
by mailbox import) instead of every default service.

## Production

Prerequisites: a container registry if you are not building on the host. This stack does not
include a reverse proxy, publish host ports, or require any external network.

```bash
cp .env.prod.example .env.prod
$EDITOR .env.prod                          # public URLs (forensics.sapython.me), registry, non-secret settings
./scripts/generate-secrets.sh              # writes ./secrets/* with mode 600 (gitignored)
# optional: put a Tailscale auth key in ./secrets/tailscale_authkey
# Gmail: put the Google OAuth Web client secret in ./secrets/google_client_secret
#        and the client ID in PROD_GOOGLE_CLIENT_ID inside .env.prod

docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  --profile mlops --profile training --profile traffic up -d
```

For a backend-only Gmail/`.eml` deployment at `forensics.sapython.me`, follow
[`docs/gmail-import-deployment.md`](docs/gmail-import-deployment.md), which lists the
targeted services to start and the ingress/redirect-URI requirements.

- **Database migrations run on deploy.** The API and orchestrator wait for
  `backend-migrate` to finish applying Alembic migrations.
- **No Traefik or published ports in the base production file.** `frontend` and
  `backend-api` communicate on the `app` bridge network. The API also joins `data`.
  Add your own ingress layer (load balancer, tunnel, separate proxy backed by an override
  file, or the optional Tailscale profile) when you need public access. `PROD_PUBLIC_API_URL`
  and `PROD_CORS_ORIGINS` only configure the frontend build and API CORS; they do not create
  routing.
- **Frontend and host monitoring are opt-in.** Enable the `frontend` profile only after
  supplying `frontend/Dockerfile`. Enable the `host-monitoring` profile on dedicated hosts
  that need Alloy, cAdvisor and node-exporter.
- **No monitoring or admin ports are published.** Grafana, Prometheus, Alertmanager, Flower,
  RabbitMQ management, Neo4j Browser, MinIO console and MLflow are reachable only on internal
  Docker networks. Use an SSH tunnel to the container IP on the protected host, or enable the
  optional Tailscale profile / add loopback-only port mappings in an override file.
- **Network layout:** `app` is a bridge network for the API, workers and runners.
  `data` and `monitoring` are internal. `runner-network` and `runner-browser` need outbound
  Internet access; enforce any OSINT egress allow-list at the host firewall.
- **MLflow** uses the `mlflow` PostgreSQL database (created by
  `infra/postgres/init/02-mlflow-database.sql` on first initialization) and MinIO. Create the
  `mlflow` bucket in MinIO before enabling the `mlops` profile. The MLflow wrapper image adds
  `psycopg2-binary` and `boto3`, which the upstream image lacks.
- **Production secrets** are file-backed Docker secrets (not Swarm-external secrets), so the
  same file works with plain `docker compose` or another orchestrator that mounts files. See
  `secrets/README.md` for the format of every secret. Set `PROD_SECRETS_DIR` to keep them
  outside the checkout.
- **RabbitMQ 4 / Redis 7** do not support the password-file variables used by some images.
  RabbitMQ receives a generated `rabbitmq_config.conf` through `RABBITMQ_CONFIG_FILE`
  (`default_user` / `default_pass`); Redis is started by
  `infra/scripts/redis-entrypoint.sh`, which builds a private runtime config from
  `/run/secrets/redis_password`.
- **MLflow bucket**: if you prefer a different bucket, change `--artifacts-destination` in
  `docker-compose.prod.yml`.

### Dokploy

Configure a Docker Compose service with this Git repository as its source and
`./docker-compose.prod.yml` as the Compose path. Set `PROD_SECRETS_DIR=../files/secrets`
in Dokploy and generate secrets in the service's persistent `files/secrets` directory.
On a rootful Docker host, keep that directory owned by root with mode `0700`. The
individual files can then be `0444` so the containers' non-root users can read their own
read-only mounts, while other host users cannot traverse the directory.

Use the production file together with the Dokploy override:

```bash
docker compose -p <dokploy-app-name> -f docker-compose.prod.yml \
  -f docker-compose.dokploy.yml up -d --build --remove-orphans --wait
```

The override binds the API to host loopback on `18400` (`DOKPLOY_API_PORT` can override it).
Forward that port over SSH to access `/health`, `/docs`, and `/api/v1/contract`.

### MinIO image note (2026)

Upstream `quay.io/minio/minio` and `minio/minio` images are no longer anonymously pullable.
Both Compose files default to `pgsty/minio:RELEASE.2026-08-04T00-00-00Z`, a maintained
drop-in MinIO-compatible fork with the same entrypoint, ports, `/data` path and
`MINIO_ROOT_*` variables (including `MINIO_ROOT_PASSWORD_FILE`). To use a private mirror of
the upstream image, set `MINIO_IMAGE` in `.env` or `.env.prod`. Development `minio-client`
uses `MINIO_MC_IMAGE` (default `pgsty/mc:RELEASE.2026-12-16T00-00-00Z`).

## Dockerfile contract

The Python Dockerfiles are in place. `frontend/` is not part of this repository skeleton yet,
so the `frontend` Compose service still expects a `./frontend/Dockerfile`.

| Service | Dockerfile | Dev target | Prod target | Production runtime |
| --- | --- | --- | --- | --- |
| `frontend` (not yet added) | `frontend/Dockerfile` (context `./frontend`) | `dev` | `prod` | `gcr.io/distroless/nodejs22-debian12:nonroot`, Next.js standalone, `/app/server.js`, listens on `3000` |
| `backend-api`, `backend-orchestrator` | `backend/Dockerfile` | `dev` | `prod` | `gcr.io/distroless/python3-debian12:nonroot` (Python 3.11), entrypoint `/usr/bin/python3.11` |
| `analysis-worker` | `services/analysis-worker/Dockerfile` | `dev` | `prod` | `python:3.12-slim-bookworm`, non-root user `10001` |
| `training-worker` | `services/analysis-worker/Dockerfile` | `dev` (reuses analysis image) | `training` | `prod` plus JupyterLab and `mlflow-skinny`; no published ports |
| `scoring-worker` | `services/scoring-worker/Dockerfile` | `dev` | `prod` | `gcr.io/distroless/python3-debian12:nonroot`, entrypoint `/usr/bin/python3.11` |
| `runner-email` | `runners/email/Dockerfile` | `dev` | `prod` | `gcr.io/distroless/python3-debian12:nonroot`, entrypoint `/usr/bin/python3.11` |
| `runner-network` | `runners/network/Dockerfile` | `dev` | `prod` | `python:3.12-slim-bookworm`, non-root user `10001` |
| `runner-browser` | `runners/browser/Dockerfile` | `dev` | `prod` | `mcr.microsoft.com/playwright/python:v1.66.0-noble` with Chromium |
| `runner-attachment` | `runners/attachment/Dockerfile` | `dev` | `prod` | `python:3.12-slim-bookworm`, non-root user `10001` |
| `runner-traffic` | `runners/traffic/Dockerfile` | `dev` | `prod` | `debian:bookworm-slim` with Python 3.11 venv, non-root user `10001` |
| `mlflow` (optional) | `infra/mlflow/Dockerfile` | n/a | n/a | `ghcr.io/mlflow/mlflow:v3.4.0` wrapper built by this repository |

Python services build from the repository root so their Dockerfiles can install the shared
packages. Dev images use Python 3.12; the distroless production images use Google's
`gcr.io/distroless/python3-debian12:nonroot`, which ships Python 3.11. Public Chainguard
`python` tags only carry Python 3.15 right now, so the code and packages target Python 3.11+
and the distroless builder uses `python:3.11-bookworm` to match its ABI.

Application conventions used by the Compose commands:

- FastAPI app: `app.main:app`, `GET /health` returning `200`, and `GET /api/v1/contract`
  listing the services from the proto descriptor.
- Celery app: `app.worker:celery_app`.
- Queues: `orchestration`, `analysis`, `scoring`, `runner_email`, `runner_network`,
  `runner_browser`, `runner_attachment`, `runner_traffic`.
- gRPC entrypoint: `python -m app.main`, binding `GRPC_HOST`/`GRPC_PORT`. Production
  distroless images set `ENTRYPOINT ["/usr/bin/python3.11"]`, so Compose passes `-m ...`
  arguments directly.
- Development hot reload mounts `./frontend` and `./backend` at `/app`; their images must
  install dependencies into `/app/node_modules` (named volume) and `/app` in the image.
- `frontend` production expects the standalone Next.js files at `/app/server.js` and
  `NEXT_PUBLIC_API_URL` / `INTERNAL_API_URL` supplied as build arguments.
- Production `frontend` health check uses `/nodejs/bin/node`; `backend-api` health check
  uses `/usr/bin/python3.11`.

### Secret consumption contract

In production every custom image must resolve environment variables ending in `_FILE` by
reading the referenced `/run/secrets/...` file and trimming the trailing newline. The main
variables are:

```text
POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password
NEO4J_PASSWORD_FILE=/run/secrets/neo4j_password
REDIS_PASSWORD_FILE=/run/secrets/redis_password
RABBITMQ_PASSWORD_FILE=/run/secrets/rabbitmq_password
MINIO_SECRET_KEY_FILE=/run/secrets/minio_root_password
APP_SECRET_KEY_FILE=/run/secrets/app_secret_key
```

Do not log these values or copy them into child-process arguments. Native images use their
own file mechanisms: PostgreSQL `POSTGRES_PASSWORD_FILE`, Neo4j `NEO4J_AUTH_FILE`, MinIO
`MINIO_ROOT_PASSWORD_FILE`, Grafana `GF_SECURITY_ADMIN_PASSWORD__FILE` and
`GF_SECURITY_SECRET_KEY__FILE`, postgres-exporter `--datasource.pass-file`, redis-exporter
`REDIS_PASSWORD_FILE` (JSON map), and Tailscale `TS_AUTHKEY=file:/run/secrets/...`.

## Observability configuration

- `infra/prometheus/prometheus.yml` (production) and `prometheus.dev.yml` (adds Traefik
  metrics) with alert rules in `infra/prometheus/alerts.yml`.
- `infra/alertmanager/alertmanager.yml` uses a null receiver; add real notification
  receivers before relying on alerts.
- `infra/loki/loki.yml`, `infra/tempo/tempo.yml`, `infra/otel/otel-collector.yml` and
  `infra/alloy/config.alloy` provide logs, traces and Docker log collection.
- `infra/grafana/provisioning/datasources/datasources.yml` provisions Prometheus, Loki and
  Tempo.
- `infra/postgres/init/01-extensions.sql` enables `pgvector` on first database initialization;
  `02-mlflow-database.sql` creates the optional `mlflow` database. On an existing PostgreSQL
  volume these init scripts do not re-run; create the database/extension manually if needed.
- `infra/rspamd/local.d/options.inc` is mounted read-only into Rspamd.

## Validation

The support configs were checked with their upstream tools (`promtool`, `amtool`, Loki
`-verify-config`, Tempo `-config.verify`, OTel Collector `validate`, Alloy `fmt`), and the
Compose files pass `docker compose config` for both default and optional profiles.

The Python skeleton passes `uv run pytest`: contract round-trips, an in-process gRPC
health/RPC call, secret-file URL helpers, FastAPI routes, and isolated import/RPC smoke
checks for every worker and runner. The backend, runner-email, runner-network,
runner-traffic, analysis-worker and scoring-worker production images were built, and the
distroless backend and runner-email images were started and queried over HTTP and gRPC.
End-to-end Compose startup still needs the frontend Dockerfile and the heavier service
dependencies listed in the architecture notes.
