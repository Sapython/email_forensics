"""Postgres engine and session helpers for the backend."""

from __future__ import annotations

from collections.abc import Generator

from email_forensics_kit import postgres_url
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

engine = create_engine(postgres_url(), pool_pre_ping=True, pool_size=5)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session
