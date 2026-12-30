"""axora_files — attachment metadata, stored in the PROJECT database.

Like axora_conversations/axora_messages, these tables live in the tenant
DB so file metadata inherits project isolation for free and dies with it.
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    func,
)

metadata = MetaData()

axora_files_table = Table(
    "axora_files",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("filename", String(255), nullable=False),
    Column("mime", String(120), nullable=False),
    Column("size_bytes", Integer, nullable=False, default=0),
    Column("storage_key", String(500), nullable=False),
    Column("extracted_text", Text, nullable=True),
    Column("extraction_status", String(16), nullable=False, default="pending"),  # pending|ok|failed|unsupported
    Column("uploaded_by", String(36), nullable=True),
    Column("conversation_id", String(36), nullable=True),
    # AX-16 V3 : liaison optionnelle à un enregistrement métier
    Column("entity", String(100), nullable=True),
    Column("record_id", String(64), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


async def ensure_files_tables(engine) -> None:
    """Idempotent — called at runtime build alongside ensure_axora_tables."""
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: metadata.create_all(c, checkfirst=True))
    # Migration légère : colonnes AX-16 V3 sur tables existantes —
    # chaque ALTER dans sa propre transaction (un échec "duplicate
    # column" ne doit pas avorter le reste, dialecte-agnostique).
    for ddl in (
        "ALTER TABLE axora_files ADD COLUMN entity VARCHAR(100)",
        "ALTER TABLE axora_files ADD COLUMN record_id VARCHAR(64)",
    ):
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql(ddl)
        except Exception:
            pass
