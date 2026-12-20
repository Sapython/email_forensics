"""gRPC servicer for runner-attachment."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import analyze_attachment


class AttachmentRunnerServicer(HealthMixin, pb_grpc.AttachmentRunnerServicer):
    service_name = "runner-attachment"

    def AnalyzeAttachment(self, request, context):
        try:
            result = analyze_attachment(
                request.investigation_id,
                request.filename,
                request.content_type,
                request.content,
            )
            return pb.AnalyzeAttachmentResponse(
                ok=True,
                sha256=result["sha256"],
                detected_type=result["detected_type"],
                findings=[pb.Finding(**finding) for finding in result["findings"]],
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(exc))
            return pb.AnalyzeAttachmentResponse(ok=False, error=str(exc))
