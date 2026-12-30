"""Payment persistence: one row per checkout attempt (control plane).

`provider_ref` is the PSP-side transaction/session id — the only key a
webhook carries. `reference` is OUR id, echoed via metadata so support
can trace a payment end-to-end.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, func

metadata = MetaData()

payments_table = Table(
    "payments",
    metadata,
    Column("id", String(36), primary_key=True),          # our reference
    Column("account_id", String(36), nullable=False, index=True),
    Column("provider", String(20), nullable=False),      # fedapay|stripe
    Column("provider_ref", String(120), nullable=True, index=True),
    Column("pack_id", String(40), nullable=False),
    Column("credits", Integer, nullable=False),
    Column("amount", Integer, nullable=False),           # smallest unit? no — major unit
    Column("currency", String(8), nullable=False, default="MGA"),
    Column("status", String(16), nullable=False, default="pending"),  # pending|paid|failed|expired
    Column("checkout_url", String(500), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("paid_at", DateTime(timezone=True), nullable=True),
)


async def ensure_payments_schema(engine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: payments_table.create(c, checkfirst=True))
