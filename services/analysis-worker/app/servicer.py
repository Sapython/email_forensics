"""gRPC servicer for analysis-worker."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import analyze


class AnalysisWorkerServicer(HealthMixin, pb_grpc.AnalysisWorkerServicer):
    service_name = "analysis-worker"

    def Analyze(self, request, context):
        try:
            result = analyze(
                request.investigation_id,
                list(request.artifact_uris),
                dict(request.parameters),
            )
            return pb.AnalyzeResponse(
                ok=True,
                findings=[pb.Finding(**finding) for finding in result["findings"]],
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(exc))
            return pb.AnalyzeResponse(ok=False, error=str(exc))
