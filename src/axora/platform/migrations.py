"""Migrations Alembic du control plane — exécutées au démarrage de l'app.

Stratégie (idempotente, zéro-config) :
  - DB vierge                  → `alembic upgrade head` crée les 14 tables
  - DB pré-Alembic (tables sans alembic_version)
                               → `stamp head` puis `upgrade head` (no-op)
  - DB à jour                   → `upgrade head` no-op ou applique les
                                 nouvelles révisions

Le schéma des tables reste défini dans les modules (*_table + MetaData) —
Alembic les introspecte via axora.platform.control_metadata. Toute évolution
de schéma = nouvelle révision (`alembic revision --autogenerate`).

⚠️ Multi-réplicas : le stamp/upgrade n'est pas verrouillé — garder
replicas: 1 tant que le control plane partage l'instance avec les tenant.db
SQLite (PVC ReadWriteOnce). Prévoir un job de migration dédié si scaling.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import create_engine, inspect

from axora.config import settings

log = logging.getLogger(__name__)


def sync_url(url: str) -> str:
    """URL async (app) → URL sync pour Alembic/psycopg3."""
    if url.startswith("sqlite+aiosqlite:///"):
        return url.replace("sqlite+aiosqlite:///", "sqlite:///", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
    return url


def _alembic_ini() -> Path:
    # src/axora/platform/migrations.py → repo root = parents[3]
    return Path(__file__).resolve().parents[3] / "alembic.ini"


def run_control_migrations() -> None:
    """Applique les migrations du control plane. Lève en cas d'erreur."""
    from alembic import command
    from alembic.config import Config

    ini = _alembic_ini()
    if not ini.exists():
        log.warning("alembic.ini introuvable (%s) — migrations ignorées", ini)
        return

    url = settings.CONTROL_PLANE_DATABASE_URL
    cfg = Config(str(ini))

    # Détection legacy : tables présentes mais pas de alembic_version
    engine = create_engine(sync_url(url))
    try:
        with engine.connect() as conn:
            insp = inspect(conn)
            legacy = insp.has_table("accounts") and not insp.has_table(
                "alembic_version"
            )
    finally:
        engine.dispose()

    if legacy:
        log.info("Control plane pré-Alembic détecté — stamp head")
        command.stamp(cfg, "head")

    command.upgrade(cfg, "head")
    log.info("Control plane migrations appliquées (%s)", url.split("@")[-1])
