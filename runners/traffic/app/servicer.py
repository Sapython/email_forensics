"""gRPC servicer for runner-traffic."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import analyze_traffic


class TrafficRunnerServicer(HealthMixin, pb_grpc.TrafficRunnerServicer):
    service_name = "runner-traffic"

    def AnalyzeTraffic(self, request, context):
        try:
            result = analyze_traffic(
                request.investigation_id, request.filename, request.pcap
            )
            return pb.AnalyzeTrafficResponse(
                ok=True,
                flows=[pb.TrafficFlow(**flow) for flow in result["flows"]],
                findings=[pb.Finding(**finding) for finding in result["findings"]],
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(exc))
            return pb.AnalyzeTrafficResponse(ok=False, error=str(exc))
