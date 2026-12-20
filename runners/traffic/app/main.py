"""gRPC entrypoint for ``runner-traffic``."""

from __future__ import annotations

from email_forensics_contracts import pb_grpc
from email_forensics_kit import serve_grpc

from app.servicer import TrafficRunnerServicer

DEFAULT_GRPC_PORT = 50055


def main() -> None:
    servicer = TrafficRunnerServicer()
    serve_grpc(
        service_name=servicer.service_name,
        default_port=DEFAULT_GRPC_PORT,
        register=lambda server: pb_grpc.add_TrafficRunnerServicer_to_server(servicer, server),
    )


if __name__ == "__main__":
    main()
