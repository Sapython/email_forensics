# Production Docker secrets

These files are mounted read-only into production containers at `/run/secrets/<name>`.
Generate them with `./scripts/generate-secrets.sh`. The generated files are ignored by git.

| Secret | Format | Consumed by |
| --- | --- | --- |
| `postgres_password` | random string | PostgreSQL, backend/workers, exporters, MLflow |
| `neo4j_password` | random string | backend/workers/runners via `NEO4J_PASSWORD_FILE` |
| `neo4j_auth` | `neo4j/<neo4j_password>` | Neo4j via `NEO4J_AUTH_FILE` |
| `redis_password` | random string | Redis wrapper, backend/workers/runners, exporter |
| `redis_exporter_password` | JSON map of target URI to password | redis-exporter |
| `rabbitmq_password` | random string | backend/workers/runners, Flower |
| `rabbitmq_config` | `default_user = ...` and `default_pass = ...` | RabbitMQ via `RABBITMQ_CONFIG_FILE` (mounted as `rabbitmq_config.conf`) |
| `minio_root_password` | random string | MinIO via `MINIO_ROOT_PASSWORD_FILE`, backend/workers/runners, MLflow |
| `grafana_admin_password` | random string | Grafana via `GF_SECURITY_ADMIN_PASSWORD__FILE` |
| `grafana_secret_key` | random string | Grafana via `GF_SECURITY_SECRET_KEY__FILE` |
| `flower_password` | random string | Flower basic auth |
| `app_secret_key` | random string | backend/workers/runners/frontend via `APP_SECRET_KEY_FILE` |
| `tailscale_authkey` | Tailscale auth key (`tskey-auth-...`) | Optional Tailscale profile |

Tailscale auth keys cannot be generated locally: put a real key (or OAuth access token)
in `tailscale_authkey` before enabling `--profile tailscale`.

Custom images are expected to resolve every environment variable ending in `_FILE`
by reading the referenced file and trimming the trailing newline.
