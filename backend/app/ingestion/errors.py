"""Mailbox connector error types shared by connectors and sync orchestration."""

from __future__ import annotations


class MailboxAuthError(RuntimeError):
    """Credentials or OAuth grant were rejected; the connection needs attention."""


class MailboxProtocolError(RuntimeError):
    """The mailbox server rejected a command or returned unusable data."""


class RetryableMailboxError(RuntimeError):
    """Transient connection/server failure; the sync job should retry."""


class MailboxHostError(ValueError):
    """A mailbox host is syntactically invalid or resolves to a blocked address."""


class MailboxResolutionError(MailboxHostError):
    """DNS resolution for a mailbox host failed or returned no addresses."""
