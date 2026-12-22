#!/bin/sh
# Production-only Redis entrypoint. The official Redis image has no native
# docker-secret support, so build a private config file from the secret.
set -eu

secret_file="${REDIS_PASSWORD_FILE:-/run/secrets/redis_password}"
if [ ! -r "$secret_file" ]; then
  echo "redis-entrypoint: cannot read secret file '$secret_file'" >&2
  exit 1
fi

umask 077
conf="$(mktemp /tmp/redis-XXXXXX.conf)"
{
  printf 'requirepass %s\n' "$(cat "$secret_file")"
  printf 'maxmemory 256mb\n'
  printf 'maxmemory-policy allkeys-lru\n'
  printf 'protected-mode yes\n'
  printf 'appendonly yes\n'
  printf 'appendfsync everysec\n'
  printf 'dir /data\n'
} > "$conf"
chown redis:redis "$conf" 2>/dev/null || true

exec /usr/local/bin/docker-entrypoint.sh redis-server "$conf"
