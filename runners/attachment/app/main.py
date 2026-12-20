"""gRPC entrypoint for ``runner-attachment``."""

from __future__ import annotations

from email_forensics_contracts import pb_grpc
from email_forensics_kit import serve_grpc

from app.servicer import AttachmentRunnerServicer

DEFAULT_GRPC_PORT = 50054


def main() -> None:
    servicer = AttachmentRunnerServicer()
    serve_grpc(
        service_name=servicer.service_name,
        default_port=DEFAULT_GRPC_PORT,
        register=lambda server: pb_grpc.add_AttachmentRunnerServicer_to_server(servicer, server),
    )


if __name__ == "__main__":
    main()
