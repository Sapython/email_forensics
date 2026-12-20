"""Business logic for runner-email; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from typing import Any


def _decode(payload: bytes, charset: str | None) -> str:
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _parts(message: Message) -> list[Message]:
    if message.is_multipart():
        return [part for part in message.walk() if not part.is_multipart()]
    return [message]


def parse_email(investigation_id: str, raw_message: bytes) -> dict[str, Any]:
    """Parse MIME structure, headers, bodies and attachments with the stdlib."""

    message = BytesParser(policy=policy.default).parsebytes(raw_message or b"")
    attachments: list[dict[str, Any]] = []
    text_body = ""
    html_body = ""

    for part in _parts(message):
        content_type = part.get_content_type()
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""

        if filename or part.get_content_disposition() == "attachment":
            attachments.append(
                {
                    "filename": filename or "",
                    "content_type": content_type,
                    "size_bytes": len(payload),
                    "content": payload,
                }
            )
            continue

        if content_type == "text/plain" and not text_body:
            text_body = _decode(payload, part.get_content_charset())
        elif content_type == "text/html" and not html_body:
            html_body = _decode(payload, part.get_content_charset())

    sender = parseaddr(message.get("From", ""))[1]
    to_addresses = [
        address for _, address in getaddresses(message.get_all("To", [])) if address
    ]

    return {
        "investigation_id": investigation_id,
        "subject": message.get("Subject", ""),
        "from_address": sender,
        "to_addresses": to_addresses,
        "text_body": text_body,
        "html_body": html_body,
        "attachments": attachments,
        "headers": {key.lower(): value for key, value in message.items()},
    }


def summary(parsed: dict[str, Any]) -> dict[str, Any]:
    """Drop raw attachment bytes so the result fits in a Celery JSON payload."""

    return {
        **{key: value for key, value in parsed.items() if key != "attachments"},
        "attachments": [
            {key: value for key, value in attachment.items() if key != "content"}
            for attachment in parsed["attachments"]
        ],
    }
