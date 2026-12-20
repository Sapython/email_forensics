"""gRPC servicer for runner-network."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin

from app.service import inspect_network


class NetworkRunnerServicer(HealthMixin, pb_grpc.NetworkRunnerServicer):
    service_name = "runner-network"

    def InspectNetwork(self, request, context):
        try:
            result = inspect_network(
                request.investigation_id,
                list(request.domains),
                list(request.urls),
                list(request.ip_addresses),
            )
            return pb.InspectNetworkResponse(
                ok=True,
                observations=[
                    pb.NetworkObservation(**observation)
                    for observation in result["observations"]
                ],
            )
        except Exception as exc:  # noqa: BLE001 - gRPC boundary returns errors
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(exc))
            return pb.InspectNetworkResponse(ok=False, error=str(exc))
