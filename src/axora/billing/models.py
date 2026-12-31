"""Billing persistence: subscriptions, credit ledger, usage events.

Control-plane tables (shared DB with accounts, separate MetaData).
The credit ledger is append-only — balance is derived, `balance_after`
is frozen per row for audit.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession

metadata = MetaData()

subscriptions_table = Table(
    "subscriptions",
    metadata,
    Column("account_id", String(36), primary_key=True),
    Column("plan", String(20), nullable=False, default="trial"),  # trial|standard|pro
    Column("status", String(20), nullable=False, default="active"),  # active|past_due|canceled
    Column("trial_ends_at", DateTime(timezone=True), nullable=True),
    Column("current_period_end", DateTime(timezone=True), nullable=True),
)

credit_ledger_table = Table(
    "credit_ledger",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("account_id", String(36), nullable=False, index=True),
    Column("delta", Integer, nullable=False),
    Column("reason", String(30), nullable=False),  # trial|topup|usage|refund|expiry|payment
    Column("ref_id", String(100), nullable=True),
    Column("balance_after", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

usage_events_table = Table(
    "usage_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("account_id", String(36), nullable=False, index=True),
    Column("conversation_id", String(64), nullable=True),
    Column("model", String(120), nullable=True),
    Column("iterations", Integer, nullable=True),
    Column("credits_charged", Integer, nullable=False, default=0),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Limites par plan pilotées par le backoffice (max_projects, max_members…).
# Une ligne = override admin ; absent → PLAN_LIMITS_JSON → défaut.
# value = -1 signifie « illimité ».
plan_limits_table = Table(
    "plan_limits",
    metadata,
    Column("plan", String(30), primary_key=True),       # trial|standard|pro|default|…
    Column("metric", String(40), primary_key=True),     # max_projects|max_members|…
    Column("value", Integer, nullable=False),
    Column("updated_by", String(36), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


async def ensure_billing_schema(engine) -> None:
    """Create billing tables on the given async engine."""
    async with engine.begin() as conn:
        for table in (subscriptions_table, credit_ledger_table, usage_events_table, plan_limits_table):
            await conn.run_sync(lambda c, t=table: t.create(c, checkfirst=True))
