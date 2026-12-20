"""Import and smoke-check each service in its own interpreter.

Every service owns a top-level ``app`` package, so each check runs in a
subprocess with only that service directory on ``PYTHONPATH``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SERVICES = [
    (
        "runners/email",
        "EmailRunnerServicer",
        "runner-email",
        50051,
        "s.ParseEmail(pb.ParseEmailRequest(raw_message=RAW), None)",
    ),
    (
        "runners/network",
        "NetworkRunnerServicer",
        "runner-network",
        50052,
        "s.InspectNetwork(pb.InspectNetworkRequest(domains=['example.com']), None)",
    ),
    (
        "runners/browser",
        "BrowserRunnerServicer",
        "runner-browser",
        50053,
        "s.InspectPage(pb.InspectPageRequest(url='https://example.com'), None)",
    ),
    (
        "runners/attachment",
        "AttachmentRunnerServicer",
        "runner-attachment",
        50054,
        "s.AnalyzeAttachment(pb.AnalyzeAttachmentRequest(filename='a.txt', content=b'hello'), None)",
    ),
    (
        "runners/traffic",
        "TrafficRunnerServicer",
        "runner-traffic",
        50055,
        "s.AnalyzeTraffic(pb.AnalyzeTrafficRequest(filename='a.pcap'), None)",
    ),
    (
        "services/analysis-worker",
        "AnalysisWorkerServicer",
        "analysis-worker",
        50056,
        "s.Analyze(pb.AnalyzeRequest(investigation_id='inv-1'), None)",
    ),
    (
        "services/scoring-worker",
        "ScoringWorkerServicer",
        "scoring-worker",
        50057,
        "s.Score(pb.ScoreRequest(investigation_id='inv-1'), None)",
    ),
]

SCRIPT = """
from email_forensics_contracts import pb
from app import main, service, servicer, worker

RAW = (
    b"From: Analyst <analyst@example.com>\\n"
    b"To: Team <team@example.com>\\n"
    b"Subject: Hello\\n"
    b"MIME-Version: 1.0\\n"
    b"Content-Type: text/plain; charset=utf-8\\n"
    b"\\n"
    b"Body text\\n"
)

s = servicer.{servicer_class}()
assert s.service_name == {service_name!r}
health = s.Health(pb.HealthRequest(), None)
assert health.status == "SERVING"
assert health.service == {service_name!r}
response = {rpc_call}
assert response.ok is True, response
assert worker.celery_app.main == {service_name!r}
assert main.DEFAULT_GRPC_PORT == {port}
print("ok")
"""


@pytest.mark.parametrize(
    "service_dir, servicer_class, service_name, port, rpc_call",
    SERVICES,
)
def test_service_imports_and_smoke_rpc(
    service_dir: str,
    servicer_class: str,
    service_name: str,
    port: int,
    rpc_call: str,
) -> None:
    script = textwrap.dedent(SCRIPT).format(
        servicer_class=servicer_class,
        service_name=service_name,
        port=port,
        rpc_call=rpc_call,
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / service_dir)
    env.setdefault("RABBITMQ_HOST", "localhost")
    env.setdefault("REDIS_HOST", "localhost")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


def test_runner_email_worker_task_parses_message() -> None:
    script = textwrap.dedent(
        SCRIPT.format(
            servicer_class="EmailRunnerServicer",
            service_name="runner-email",
            port=50051,
            rpc_call="s.ParseEmail(pb.ParseEmailRequest(raw_message=RAW), None)",
        )
        + textwrap.dedent(
            """
            import base64

            result = worker.parse_email_task("inv-1", base64.b64encode(RAW).decode())
            assert result["ok"] is True
            assert result["email"]["subject"] == "Hello"
            assert result["email"]["from_address"] == "analyst@example.com"
            print("worker ok")
            """
        )
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "runners/email")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "worker ok" in result.stdout


def test_runner_email_worker_parses_object_key_and_reports_errors() -> None:
    script = textwrap.dedent(
        SCRIPT.format(
            servicer_class="EmailRunnerServicer",
            service_name="runner-email",
            port=50051,
            rpc_call="s.ParseEmail(pb.ParseEmailRequest(raw_message=RAW), None)",
        )
        + textwrap.dedent(
            """
            from unittest.mock import patch

            with patch.object(worker, "get_raw_message", return_value=RAW) as fetch, \
                 patch.object(worker, "put_json_object") as store:
                result = worker.parse_email_object_task("inv-1", "investigations/inv-1/emails/x.eml")
            fetch.assert_called_once_with("investigations/inv-1/emails/x.eml")
            store.assert_called_once()
            parsed_key, parsed_summary = store.call_args.args
            assert parsed_key.startswith("investigations/inv-1/parsed/")
            assert parsed_summary["subject"] == "Hello"
            assert parsed_summary["text_body"] == "Body text\\n"
            # Celery must not receive message bodies in the task return value.
            assert result == {"ok": True}

            with patch.object(worker, "get_raw_message", side_effect=RuntimeError("minio down")):
                failed = worker.parse_email_object_task("inv-1", "missing.eml")
            assert failed["ok"] is False
            assert "minio down" in failed["error"]
            print("worker object ok")
            """
        )
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "runners/email")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "worker object ok" in result.stdout
