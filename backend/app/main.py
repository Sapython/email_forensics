"""FastAPI entrypoint for ``backend-api``."""

from __future__ import annotations

from email_forensics_contracts import pb
from email_forensics_kit import env
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

SERVICE_NAME = "backend-api"
SERVICE_VERSION = "0.1.0"


def create_app() -> FastAPI:
    app = FastAPI(title="Email Forensics API", version=SERVICE_VERSION)

    origins = [
        origin.strip()
        for origin in (env("CORS_ORIGINS", "") or "").split(",")
        if origin.strip()
    ]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok", "service": SERVICE_NAME, "version": SERVICE_VERSION}

    @app.get("/api/v1/contract", tags=["system"])
    def contract_info() -> dict[str, object]:
        """Expose the shared gRPC contract loaded from email_forensics.proto."""

        return {
            "package": pb.DESCRIPTOR.package,
            "services": sorted(pb.DESCRIPTOR.services_by_name),
        }

    return app


app = create_app()
