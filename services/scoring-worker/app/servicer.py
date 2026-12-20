"""gRPC servicer for scoring-worker."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import score


class ScoringWorkerServicer(HealthMixin, pb_grpc.ScoringWorkerServicer):
    service_name = "scoring-worker"

    def Score(self, request, context):
        try:
            result = score(
                request.investigation_id,
                list(request.findings),
                list(request.network_observations),
                list(request.attachment_findings),
            )
            return pb.ScoreResponse(
                ok=True,
                score=result["score"],
                severity=result["severity"],
                reasons=result["reasons"],
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(exc))
            return pb.ScoreResponse(ok=False, error=str(exc))
