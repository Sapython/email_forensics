"""Run Alembic migrations programmatically.

Usage:
    python -m app.migrate upgrade head
    python -m app.migrate downgrade -1
"""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from email_forensics_kit import postgres_url


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", postgres_url())
    return cfg


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("usage: python -m app.migrate <alembic command> [args...]")
    command_name, *rest = args
    cfg = alembic_config()
    command_fn = getattr(command, command_name, None)
    if command_fn is None:
        raise SystemExit(f"unknown alembic command: {command_name}")
    command_fn(cfg, *rest)


if __name__ == "__main__":
    main()
