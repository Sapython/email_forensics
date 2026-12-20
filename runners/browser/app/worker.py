"""Celery tasks for runner-browser."""

from __future__ import annotations

from typing import Any

from email_forensics_kit import create_celery_app

from app.service import inspect_page

celery_app = create_celery_app("runner-browser", default_queue="runner_browser")


@celery_app.task(name="runner_browser.inspect_page")
def inspect_page_task(
    investigation_id: str, url: str, take_screenshot: bool = False
) -> dict[str, Any]:
    page = dict(inspect_page(investigation_id, url, take_screenshot))
    screenshot = page.pop("screenshot", b"")
    page["screenshot_bytes"] = len(screenshot)
    return {"ok": True, "page": page}
