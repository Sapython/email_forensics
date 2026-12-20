#!/usr/bin/env bash
# Generate file-backed Docker secrets for docker-compose.prod.yml.
# Existing non-empty secret files are preserved. Never commit ./secrets/*.
set -euo pipefail

umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SECRETS_DIR="${1:-$ROOT_DIR/secrets}"

mkdir -p "$SECRETS_DIR"

command -v openssl >/dev/null 2>&1 || {
  echo "generate-secrets: openssl is required" >&2
  exit 1
}

gen_hex() {
  local name="$1"
  local bytes="${2:-32}"
  local file="$SECRETS_DIR/$name"

  if [[ -s "$file" ]]; then
    chmod 600 "$file"
    echo "  keep  $name"
    return
  fi

  openssl rand -hex "$bytes" > "$file"
  chmod 600 "$file"
  echo "  create $name"
}

gen_hex postgres_password 32
gen_hex neo4j_password 32
gen_hex redis_password 32
gen_hex rabbitmq_password 32
gen_hex minio_root_password 32
gen_hex grafana_admin_password 16
gen_hex grafana_secret_key 32
gen_hex flower_password 16
gen_hex app_secret_key 32
gen_hex api_key 32
gen_hex token_encryption_key 32

# Neo4j's NEO4J_AUTH_FILE expects the full "user/password" value.
tmp="$(mktemp "$SECRETS_DIR/.neo4j_auth.XXXXXX")"
printf 'neo4j/%s\n' "$(cat "$SECRETS_DIR/neo4j_password")" > "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$SECRETS_DIR/neo4j_auth"

# RabbitMQ 4 has no RABBITMQ_DEFAULT_PASS_FILE; mount a generated config file.
# If PROD_RABBITMQ_USER is changed from the default, regenerate with
# PROD_RABBITMQ_USER=<user> ./scripts/generate-secrets.sh.
tmp="$(mktemp "$SECRETS_DIR/.rabbitmq_config.XXXXXX")"
printf 'default_user = %s\ndefault_pass = %s\n' \
  "${PROD_RABBITMQ_USER:-emailforensics}" \
  "$(cat "$SECRETS_DIR/rabbitmq_password")" > "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$SECRETS_DIR/rabbitmq_config"

# redis_exporter's REDIS_PASSWORD_FILE is a JSON map: target URI -> password.
tmp="$(mktemp "$SECRETS_DIR/.redis_exporter_password.XXXXXX")"
printf '{"redis://redis:6379":"%s"}\n' "$(cat "$SECRETS_DIR/redis_password")" > "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$SECRETS_DIR/redis_exporter_password"

# Tailscale auth keys are issued by the Tailscale admin console, not generated.
ts_file="$SECRETS_DIR/tailscale_authkey"
if [[ ! -e "$ts_file" ]]; then
  : > "$ts_file"
  chmod 600 "$ts_file"
fi
if [[ ! -s "$ts_file" ]]; then
  echo "  NOTE  tailscale_authkey is empty; populate it before using --profile tailscale"
fi

# The Google OAuth client secret is issued by Google Cloud, not generated.
google_file="$SECRETS_DIR/google_client_secret"
if [[ ! -e "$google_file" ]]; then
  : > "$google_file"
  chmod 600 "$google_file"
fi
if [[ ! -s "$google_file" ]]; then
  echo "  NOTE  google_client_secret is empty; populate it before connecting Gmail"
fi

echo "Secrets are ready in $SECRETS_DIR (mode 600)."
