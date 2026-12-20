"""gRPC entrypoint for ``runner-browser``."""

from __future__ import annotations

from email_forensics_contracts import pb_grpc
from email_forensics_kit import serve_grpc

from app.servicer import BrowserRunnerServicer

DEFAULT_GRPC_PORT = 50053


def main() -> None:
    servicer = BrowserRunnerServicer()
    serve_grpc(
        service_name=servicer.service_name,
        default_port=DEFAULT_GRPC_PORT,
        register=lambda server: pb_grpc.add_BrowserRunnerServicer_to_server(servicer, server),
    )


if __name__ == "__main__":
    main()
