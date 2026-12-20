"""Checks for the shared proto contract and gRPC wiring."""

from __future__ import annotations

import grpc
from email_forensics_contracts import pb, pb_grpc
from email_forensics_kit import HealthMixin, create_grpc_server

EXPECTED_SERVICES = {
    "EmailRunner",
    "NetworkRunner",
    "BrowserRunner",
    "AttachmentRunner",
    "TrafficRunner",
    "AnalysisWorker",
    "ScoringWorker",
}


def test_contract_exposes_every_service() -> None:
    assert pb.DESCRIPTOR.package == "email_forensics.v1"
    assert set(pb.DESCRIPTOR.services_by_name) == EXPECTED_SERVICES


def test_health_message_round_trip() -> None:
    response = pb.HealthResponse(status="SERVING", service="demo", version="0.1.0")
    decoded = pb.HealthResponse.FromString(response.SerializeToString())
    assert decoded == response


class _DemoEmailRunner(HealthMixin, pb_grpc.EmailRunnerServicer):
    service_name = "demo-email"

    def ParseEmail(self, request, context):
        return pb.ParseEmailResponse(
            ok=True,
            email=pb.ParsedEmail(subject=request.raw_message.decode()),
        )


def test_grpc_health_and_rpc_round_trip() -> None:
    server = create_grpc_server(
        lambda srv: pb_grpc.add_EmailRunnerServicer_to_server(
            _DemoEmailRunner(), srv
        )
    )
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            grpc.channel_ready_future(channel).result(timeout=5)
            stub = pb_grpc.EmailRunnerStub(channel)
            health = stub.Health(pb.HealthRequest(), timeout=5)
            parsed = stub.ParseEmail(
                pb.ParseEmailRequest(raw_message=b"hello"), timeout=5
            )
    finally:
        server.stop(0).wait()

    assert health.status == "SERVING"
    assert health.service == "demo-email"
    assert parsed.ok is True
    assert parsed.email.subject == "hello"
