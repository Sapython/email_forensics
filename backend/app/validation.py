"""Shared input validation patterns for API routes."""

from __future__ import annotations

# Investigation IDs become part of MinIO object keys, so keep them to a small
# safe alphabet instead of accepting arbitrary path-like strings.
INVESTIGATION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
