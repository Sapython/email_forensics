"""Mailbox host validation, SSRF protection, and TLS context helpers."""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl

from email_forensics_kit import env_bool

from .errors import MailboxHostError, MailboxResolutionError

_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def normalize_host(value: str) -> str:
    """Return a canonical hostname or IP literal, rejecting URL/path syntax."""

    if not isinstance(value, str):
        raise MailboxHostError("mailbox host must be a string")
    host = value.strip()
    if not host:
        raise MailboxHostError("mailbox host is required")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or any(ord(ch) < 33 or ord(ch) == 127 for ch in host):
        raise MailboxHostError("mailbox host contains invalid characters")

    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass

    if "://" in host or "/" in host or "@" in host or "\\" in host:
        raise MailboxHostError("mailbox host must be a hostname or IP address, not a URL")
    host = host.removesuffix(".")
    if not host:
        raise MailboxHostError("mailbox host is required")

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise MailboxHostError("mailbox host is not a valid hostname") from exc
    if len(ascii_host) > 253:
        raise MailboxHostError("mailbox host is too long")
    labels = ascii_host.split(".")
    if any(not _LABEL_RE.fullmatch(label) for label in labels):
        raise MailboxHostError("mailbox host is not a valid hostname")
    return ascii_host


def allow_private_hosts() -> bool:
    """Operator-controlled switch for trusted internal/dev mailbox servers."""

    return env_bool("MAILBOX_ALLOW_PRIVATE_HOSTS", False)


def resolve_mailbox_address(
    host: str, port: int, *, allow_private: bool | None = None
) -> str:
    """Resolve a mailbox host and return one address safe to connect to.

    Every resolved address is checked; mixed public/private DNS answers are
    rejected. Connectors pin this returned IP for the TCP connection while
    keeping the original hostname for TLS SNI and certificate verification,
    which closes the DNS-rebinding gap between validation and connect.
    """

    normalized = normalize_host(host)
    if allow_private is None:
        allow_private = allow_private_hosts()
    try:
        infos = socket.getaddrinfo(normalized, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise MailboxResolutionError(
            f"could not resolve mailbox host {normalized!r}"
        ) from exc
    if not infos:
        raise MailboxResolutionError(f"mailbox host {normalized!r} resolved to no addresses")

    candidates: list[tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address]] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not allow_private and not address.is_global:
            raise MailboxHostError(
                f"mailbox host {normalized!r} resolves to a non-public address; "
                "private/loopback servers require MAILBOX_ALLOW_PRIVATE_HOSTS=true"
            )
        candidates.append((raw_ip, address))
    if not candidates:
        raise MailboxResolutionError(
            f"mailbox host {normalized!r} resolved to no usable addresses"
        )
    # Prefer IPv4 when both families are available: containers often lack an
    # IPv6 route even when DNS advertises an AAAA record.
    for raw_ip, address in candidates:
        if isinstance(address, ipaddress.IPv4Address):
            return raw_ip
    return candidates[0][0]


def mailbox_ssl_context() -> ssl.SSLContext:
    """TLS context that verifies certificates and hostnames (never unverified)."""

    context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context
