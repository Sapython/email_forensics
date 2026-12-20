"""gRPC servicer for runner-browser."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import inspect_page


class BrowserRunnerServicer(HealthMixin, pb_grpc.BrowserRunnerServicer):
    service_name = "runner-browser"

    def InspectPage(self, request, context):
        try:
            page = inspect_page(
                request.investigation_id, request.url, request.take_screenshot
            )
            return pb.InspectPageResponse(
                ok=True,
                page=pb.PageObservation(
                    final_url=page["final_url"],
                    title=page["title"],
                    status_code=page["status_code"],
                    resources=page["resources"],
                    screenshot_mime_type=page["screenshot_mime_type"],
                    screenshot=page["screenshot"],
                    metadata=page["metadata"],
                ),
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(exc))
            return pb.InspectPageResponse(ok=False, error=str(exc))
