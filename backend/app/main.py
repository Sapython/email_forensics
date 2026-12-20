"""FastAPI entrypoint for ``backend-api``."""

from __future__ import annotations

from email_forensics_contracts import pb
from email_forensics_kit import env
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.routes.connections import router as connections_router
from app.routes.emails import router as emails_router
from app.routes.oauth import router as oauth_router

SERVICE_NAME = "backend-api"
SERVICE_VERSION = "0.1.0"


def create_app() -> FastAPI:
    app = FastAPI(title="Email Forensics API", version=SERVICE_VERSION)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Never echo submitted input back: mailbox connection requests contain
        # passwords, and FastAPI's default 422 payload includes "input".
        errors = [
            {
                "loc": list(error.get("loc", ())),
                "msg": error.get("msg", "invalid value"),
                "type": error.get("type", "value_error"),
            }
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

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

    app.include_router(emails_router)
    app.include_router(connections_router)
    app.include_router(oauth_router)

    return app


app = create_app()
