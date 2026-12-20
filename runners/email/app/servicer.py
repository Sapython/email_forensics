"""gRPC servicer for runner-email."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import parse_email


class EmailRunnerServicer(HealthMixin, pb_grpc.EmailRunnerServicer):
    service_name = "runner-email"

    def ParseEmail(self, request, context):
        try:
            parsed = parse_email(request.investigation_id, request.raw_message)
            return pb.ParseEmailResponse(
                ok=True,
                email=pb.ParsedEmail(
                    subject=parsed["subject"],
                    from_address=parsed["from_address"],
                    to_addresses=parsed["to_addresses"],
                    text_body=parsed["text_body"],
                    html_body=parsed["html_body"],
                    attachments=[
                        pb.Attachment(**attachment)
                        for attachment in parsed["attachments"]
                    ],
                    headers=parsed["headers"],
                ),
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(exc))
            return pb.ParseEmailResponse(ok=False, error=str(exc))
