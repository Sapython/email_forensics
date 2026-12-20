"""Raw evidence storage helpers backed by MinIO.

Raw RFC 822 bytes are the forensic source of truth. Objects are content
addressed by SHA-256 so re-importing a message overwrites the same key.
"""

from __future__ import annotations

import hashlib
import json
import threading
from io import BytesIO
from typing import Any

from minio import Minio
from minio.error import S3Error

from .config import ConfigError, env, env_bool, env_or_file

_ensured_buckets: set[tuple[str, str, str, bool]] = set()
_ensured_buckets_lock = threading.Lock()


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


def parsed_message_key(investigation_id: str, sha256: str) -> str:
    """Key for runner-email's parsed summary JSON (no attachment bytes)."""

    return f"investigations/{investigation_id}/parsed/{sha256}.json"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ensure_bucket() -> None:
    client = _client()
    bucket = raw_bucket()
    cache_key = (
        env("MINIO_ENDPOINT", "minio:9000") or "minio:9000",
        env("MINIO_ACCESS_KEY") or "",
        bucket,
        env_bool("MINIO_SECURE", False),
    )
    with _ensured_buckets_lock:
        if cache_key in _ensured_buckets:
            return
        if not client.bucket_exists(bucket):
            try:
                client.make_bucket(bucket)
            except S3Error as exc:
                # Another worker may have created the bucket concurrently.
                if exc.code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                    raise
        _ensured_buckets.add(cache_key)


def _put_bytes(key: str, payload: bytes, *, content_type: str) -> None:
    client = _client()
    bucket = raw_bucket()

    def _put() -> None:
        client.put_object(
            bucket,
            key,
            BytesIO(payload),
            length=len(payload),
            content_type=content_type,
        )

    ensure_bucket()
    try:
        _put()
    except S3Error as exc:
        # The bucket may have been removed after this process cached it.
        if exc.code != "NoSuchBucket":
            raise
        with _ensured_buckets_lock:
            _ensured_buckets.clear()
        ensure_bucket()
        _put()


def put_raw_message(key: str, raw: bytes) -> str:
    _put_bytes(key, raw, content_type="message/rfc822")
    return key


def get_raw_message(key: str) -> bytes:
    response = _client().get_object(raw_bucket(), key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def put_json_object(key: str, data: Any) -> str:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    _put_bytes(key, payload, content_type="application/json")
    return key


def get_json_object(key: str) -> Any:
    return json.loads(get_raw_message(key).decode("utf-8"))
