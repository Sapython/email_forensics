"""Tiny gRPC server and health helpers shared by servicer entrypoints."""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Callable
from concurrent import futures

import grpc
from email_forensics_contracts import pb

from .config import env, env_int

logger = logging.getLogger(__name__)

RegisterFn = Callable[[grpc.Server], None]


class HealthMixin:
    """Implements the contract's ``Health`` RPC for a servicer class.

    A generated servicer should inherit from this mixin first:

        class EmailRunnerServicer(HealthMixin, pb_grpc.EmailRunnerServicer):
            service_name = "runner-email"
    """

    service_name: str = "unknown"

    def Health(
        self, request: pb.HealthRequest, context: grpc.ServicerContext
    ) -> pb.HealthResponse:
        return pb.HealthResponse(
            status="SERVING",
            service=self.service_name,
            version=env("SERVICE_VERSION", "0.1.0") or "0.1.0",
        )


def create_grpc_server(register: RegisterFn, *, max_workers: int | None = None) -> grpc.Server:
    """Build a server, register servicers, and return it without starting it."""

    workers = max_workers or env_int("GRPC_MAX_WORKERS", 10)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=workers))
    register(server)
    return server


def serve_grpc(
    *,
    service_name: str,
    default_port: int,
    register: RegisterFn,
    default_host: str = "0.0.0.0",
) -> None:
    """Start a gRPC server and block until SIGTERM/SIGINT."""

    logging.basicConfig(
        level=(env("LOG_LEVEL", "INFO") or "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    host = env("GRPC_HOST", default_host) or default_host
    port = env_int("GRPC_PORT", default_port)
    server = create_grpc_server(register)
    try:
        bound_port = server.add_insecure_port(f"{host}:{port}")
    except RuntimeError:
        bound_port = 0
    if bound_port == 0:
        raise RuntimeError(f"{service_name}: could not bind gRPC server on {host}:{port}")

    server.start()
    logger.info("%s gRPC server listening on %s:%s", service_name, host, bound_port)

    stop = threading.Event()

    def _request_stop(signum: int, _frame: object) -> None:
        logger.info("%s received signal %s, shutting down", service_name, signum)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _request_stop)
        except ValueError:
            # Signal handlers can only be installed from the main thread.
            pass

    try:
        while not stop.wait(timeout=1.0):
            pass
    except KeyboardInterrupt:
        stop.set()
    finally:
        server.stop(grace=5).wait()
        logger.info("%s gRPC server stopped", service_name)
