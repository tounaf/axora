"""PaymentService — orchestrates packs, checkout sessions and webhooks.

The only writer of `payments` rows and the only caller of
`billing_service.credit(..., reason="payment")`. Webhook handling is
idempotent: the `pending → paid` claim is atomic, so duplicate
deliveries can never double-credit.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update

from axora.billing.service import billing_service
from axora.config import settings
from axora.payments.fedapay import FedaPayProvider
from axora.payments.interface import PaymentProvider
from axora.payments.models import ensure_payments_schema, payments_table
from axora.payments.stripe_provider import StripeProvider
from axora.platform.control_db import ControlSessionLocal, engine as control_engine

logger = logging.getLogger("axora.payments")

# Default credit packs (MGA). Override with CREDIT_PACKS_JSON.
DEFAULT_PACKS: list[dict[str, Any]] = [
    {"id": "starter", "label": "Starter", "credits": 1000, "amount": 5000, "currency": "MGA"},
    {"id": "pro", "label": "Pro", "credits": 6000, "amount": 25000, "currency": "MGA"},
    {"id": "business", "label": "Business", "credits": 15000, "amount": 50000, "currency": "MGA"},
]


class PaymentsNotConfigured(Exception):
    pass


class PaymentService:
    def __init__(self, session_factory=ControlSessionLocal, engine=None, billing=None, provider_override=None) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._billing = billing or billing_service
        self._schema_ready = False
        self._providers: dict[str, PaymentProvider] = dict(provider_override or {})

    async def _ensure(self) -> None:
        if not self._schema_ready:
            await ensure_payments_schema(self._engine or control_engine)
            self._schema_ready = True

    # ---------- providers ----------

    def _provider(self, name: str | None = None) -> PaymentProvider:
        provider_name = name or settings.PAYMENT_PROVIDER
        if provider_name in self._providers:
            return self._providers[provider_name]
        if provider_name == "none":
            raise PaymentsNotConfigured("Aucun prestataire de paiement configuré.")
        if provider_name == "fedapay":
            p = FedaPayProvider(
                secret_key=settings.FEDAPAY_SECRET_KEY,
                webhook_secret=settings.FEDAPAY_WEBHOOK_SECRET,
                environment=settings.FEDAPAY_ENVIRONMENT,
            )
        elif provider_name == "stripe":
            p = StripeProvider(
                secret_key=settings.STRIPE_SECRET_KEY,
                webhook_secret=settings.STRIPE_WEBHOOK_SECRET,
            )
        else:
            raise PaymentsNotConfigured(f"Provider inconnu : {provider_name}")
        self._providers[provider_name] = p
        return p

    def configured_providers(self) -> list[str]:
        return [n for n in ("fedapay", "stripe") if getattr(settings, f"{n.upper()}_SECRET_KEY")]

    # ---------- packs ----------

    def packs(self) -> list[dict[str, Any]]:
        if settings.CREDIT_PACKS_JSON:
            try:
                return json.loads(settings.CREDIT_PACKS_JSON)
            except ValueError:
                logger.warning("CREDIT_PACKS_JSON invalide — packs par défaut utilisés")
        return DEFAULT_PACKS

    def get_pack(self, pack_id: str) -> dict[str, Any] | None:
        return next((p for p in self.packs() if p["id"] == pack_id), None)

    # ---------- checkout ----------

    async def create_checkout(
        self,
        account_id: str,
        customer_email: str | None,
        pack_id: str,
        customer_firstname: str | None = None,
    ) -> dict[str, Any]:
        pack = self.get_pack(pack_id)
        if pack is None:
            raise KeyError(f"Pack inconnu : {pack_id}")
        provider = self._provider()

        reference = str(uuid.uuid4())
        base = settings.PAYMENT_PUBLIC_URL.rstrip("/")
        success_url = f"{base}/account?payment=success&ref={reference}" if base else ""
        cancel_url = f"{base}/account?payment=cancelled" if base else ""

        await self._ensure()
        async with self._session_factory() as session:
            await session.execute(
                payments_table.insert().values(
                    id=reference,
                    account_id=account_id,
                    provider=provider.name,
                    pack_id=pack["id"],
                    credits=pack["credits"],
                    amount=pack["amount"],
                    currency=pack.get("currency", "MGA"),
                    status="pending",
                )
            )
            await session.commit()

        try:
            checkout = await provider.create_checkout(
                reference=reference,
                description=f"Axora — Pack {pack['label']} ({pack['credits']} crédits)",
                amount=int(pack["amount"]),
                currency=pack.get("currency", "MGA"),
                customer_email=customer_email,
                success_url=success_url or "https://localhost/account",
                cancel_url=cancel_url or "https://localhost/account",
                customer_firstname=customer_firstname,
            )
        except Exception:
            async with self._session_factory() as session:
                await session.execute(
                    update(payments_table)
                    .where(payments_table.c.id == reference)
                    .values(status="failed")
                )
                await session.commit()
            raise

        async with self._session_factory() as session:
            await session.execute(
                update(payments_table)
                .where(payments_table.c.id == reference)
                .values(provider_ref=checkout.provider_ref, checkout_url=checkout.url)
            )
            await session.commit()

        return {
            "reference": reference,
            "checkout_url": checkout.url,
            "provider": provider.name,
            "pack": pack,
        }

    # ---------- webhook ----------

    async def handle_webhook(
        self, provider_name: str, headers: dict[str, str], raw_body: bytes
    ) -> dict[str, Any]:
        provider = self._provider(provider_name)
        notification = provider.parse_notification(headers, raw_body)
        if notification is None:
            raise ValueError("Signature invalide ou événement non reconnu.")
        if notification.approved is None:
            return {"received": True, "handled": False}

        await self._ensure()
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(payments_table).where(
                        payments_table.c.provider_ref == notification.provider_ref
                    )
                )
            ).mappings().first()
            if row is None:
                logger.warning("webhook %s: unknown provider_ref %s", provider_name, notification.provider_ref)
                return {"received": True, "handled": False}

            # Atomic claim: only the first delivery flips pending → paid/failed.
            new_status = "paid" if notification.approved else "failed"
            claimed = (
                await session.execute(
                    update(payments_table)
                    .where(
                        payments_table.c.id == row["id"],
                        payments_table.c.status == "pending",
                    )
                    .values(status=new_status, paid_at=datetime.now(timezone.utc) if notification.approved else None)
                )
            ).rowcount
            await session.commit()
            payment = dict(row)

        if not claimed:
            return {"received": True, "handled": False, "duplicate": True}
        if notification.approved:
            await self._billing.credit(
                payment["account_id"],
                payment["credits"],
                reason="payment",
                ref_id=payment["id"],
            )
            logger.info("payment %s paid → +%d crédits à %s", payment["id"], payment["credits"], payment["account_id"])
        return {"received": True, "handled": True, "status": new_status}

    # ---------- status ----------

    async def payment_status(self, reference: str, account_id: str) -> dict[str, Any] | None:
        await self._ensure()
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(payments_table).where(
                        payments_table.c.id == reference,
                        payments_table.c.account_id == account_id,
                    )
                )
            ).mappings().first()
            return dict(row) if row else None


payment_service = PaymentService()
