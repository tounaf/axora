"""Billing service: credit ledger, trial bootstrap, usage metering.

`CreditGate` is the port the agent runtime depends on — debit before
spending, balance query for the account page. All writes are
append-only ledger entries with a frozen `balance_after`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from axora.billing.models import (
    credit_ledger_table,
    ensure_billing_schema,
    subscriptions_table,
    usage_events_table,
)
from axora.config import settings
from axora.platform.control_db import ControlSessionLocal

logger = logging.getLogger("axora.billing")

TRIAL_DAYS = 14


class InsufficientCredits(Exception):
    def __init__(self, balance: int, required: int) -> None:
        super().__init__(f"Crédits insuffisants : {balance} < {required}")
        self.balance = balance
        self.required = required


class CreditGate(Protocol):
    """Port consumed by the agent runtime / API layer."""

    async def balance(self, account_id: str) -> int: ...
    async def debit(self, account_id: str, amount: int, reason: str, ref_id: str | None = None) -> int: ...
    async def ensure_trial(self, account_id: str) -> None: ...


class BillingService:
    def __init__(self, session_factory=ControlSessionLocal, engine=None) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._schema_ready = False

    async def _ensure(self) -> None:
        if not self._schema_ready:
            from axora.platform.control_db import engine as default_engine

            await ensure_billing_schema(self._engine or default_engine)
            self._schema_ready = True

    async def balance(self, account_id: str) -> int:
        async with self._session_factory() as session:
            await self._ensure()
            row = (
                await session.execute(
                    select(func.coalesce(func.sum(credit_ledger_table.c.delta), 0)).where(
                        credit_ledger_table.c.account_id == account_id
                    )
                )
            ).scalar()
            return int(row or 0)

    async def debit(self, account_id: str, amount: int, reason: str, ref_id: str | None = None) -> int:
        """Append a negative ledger entry. Raises InsufficientCredits if it would go below 0."""
        async with self._session_factory() as session:
            await self._ensure()
            current = int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(credit_ledger_table.c.delta), 0)).where(
                            credit_ledger_table.c.account_id == account_id
                        )
                    )
                ).scalar()
                or 0
            )
            if current < amount:
                raise InsufficientCredits(current, amount)
            new_balance = current - amount
            await session.execute(
                credit_ledger_table.insert().values(
                    account_id=account_id,
                    delta=-amount,
                    reason=reason,
                    ref_id=ref_id,
                    balance_after=new_balance,
                )
            )
            await session.commit()
            return new_balance

    async def credit(self, account_id: str, amount: int, reason: str, ref_id: str | None = None) -> int:
        """Append a positive ledger entry (topup, trial, refund, payment)."""
        async with self._session_factory() as session:
            await self._ensure()
            current = int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(credit_ledger_table.c.delta), 0)).where(
                            credit_ledger_table.c.account_id == account_id
                        )
                    )
                ).scalar()
                or 0
            )
            new_balance = current + amount
            await session.execute(
                credit_ledger_table.insert().values(
                    account_id=account_id,
                    delta=amount,
                    reason=reason,
                    ref_id=ref_id,
                    balance_after=new_balance,
                )
            )
            await session.commit()
            return new_balance

    async def ensure_trial(self, account_id: str) -> None:
        """Idempotent: grant trial credits + subscription row on first use."""
        async with self._session_factory() as session:
            await self._ensure()
            existing = (
                await session.execute(
                    select(subscriptions_table.c.account_id).where(
                        subscriptions_table.c.account_id == account_id
                    )
                )
            ).first()
            if existing:
                return
            await session.execute(
                subscriptions_table.insert().values(
                    account_id=account_id,
                    plan="trial",
                    status="active",
                    trial_ends_at=datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS),
                )
            )
            current = int(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(credit_ledger_table.c.delta), 0)).where(
                            credit_ledger_table.c.account_id == account_id
                        )
                    )
                ).scalar()
                or 0
            )
            if current == 0 and settings.TRIAL_CREDITS > 0:
                await session.execute(
                    credit_ledger_table.insert().values(
                        account_id=account_id,
                        delta=settings.TRIAL_CREDITS,
                        reason="trial",
                        ref_id="trial-bootstrap",
                        balance_after=settings.TRIAL_CREDITS,
                    )
                )
            await session.commit()

    async def record_usage(
        self,
        account_id: str,
        conversation_id: str | None,
        model: str | None,
        iterations: int | None,
        credits_charged: int,
    ) -> None:
        async with self._session_factory() as session:
            await self._ensure()
            await session.execute(
                usage_events_table.insert().values(
                    account_id=account_id,
                    conversation_id=conversation_id,
                    model=model,
                    iterations=iterations,
                    credits_charged=credits_charged,
                )
            )
            await session.commit()

    async def usage_history(self, account_id: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            await self._ensure()
            rows = (
                await session.execute(
                    select(usage_events_table)
                    .where(usage_events_table.c.account_id == account_id)
                    .order_by(usage_events_table.c.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).mappings().all()
            return [dict(r) for r in rows]

    async def ledger_history(self, account_id: str, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            await self._ensure()
            rows = (
                await session.execute(
                    select(credit_ledger_table)
                    .where(credit_ledger_table.c.account_id == account_id)
                    .order_by(credit_ledger_table.c.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).mappings().all()
            return [dict(r) for r in rows]

    async def subscription(self, account_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            await self._ensure()
            row = (
                await session.execute(
                    select(subscriptions_table).where(subscriptions_table.c.account_id == account_id)
                )
            ).mappings().first()
            return dict(row) if row else None

    async def set_plan(self, account_id: str, plan: str) -> None:
        async with self._session_factory() as session:
            await self._ensure()
            await session.execute(
                subscriptions_table.update()
                .where(subscriptions_table.c.account_id == account_id)
                .values(plan=plan)
            )
            await session.commit()


billing_service = BillingService()
