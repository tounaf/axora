"""Alembic env — control plane Axora.

Lit CONTROL_PLANE_DATABASE_URL depuis settings (.env) et le convertit en
URL synchrone pour les migrations :
  postgresql://… / postgresql+psycopg://… → psycopg3 (sync)
  sqlite+aiosqlite:///…                  → sqlite:///
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import create_engine

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from axora.config import settings  # noqa: E402
from axora.platform.control_metadata import control_metadata  # noqa: E402
from axora.platform.migrations import sync_url  # noqa: E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = control_metadata
_sync_url = sync_url


def run_migrations_offline() -> None:
    context.configure(
        url=_sync_url(settings.CONTROL_PLANE_DATABASE_URL),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_sync_url(settings.CONTROL_PLANE_DATABASE_URL))
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
