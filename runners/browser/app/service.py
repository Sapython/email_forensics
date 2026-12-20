"""Business logic for runner-browser; shared by gRPC and Celery entrypoints."""

from __future__ import annotations

from typing import Any


def inspect_page(
    investigation_id: str, url: str, take_screenshot: bool = False
) -> dict[str, Any]:
    """Placeholder for a Playwright page visit.

    Replace this with Chromium network inspection and optional screenshots.
    """

    return {
        "investigation_id": investigation_id,
        "final_url": url,
        "title": "",
        "status_code": 0,
        "resources": [],
        "screenshot_mime_type": "",
        "screenshot": b"",
        "metadata": {
            "status": "stub",
            "take_screenshot": "true" if take_screenshot else "false",
        },
    }
