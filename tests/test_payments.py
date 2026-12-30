"""AX-12 P3 — payments: port, FedaPay signature, idempotent webhook credit."""

import hashlib
import hmac
import json
import time

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from axora.billing.models import (
    credit_ledger_table,
    ensure_billing_schema,
    subscriptions_table,
    usage_events_table,
)
from axora.billing.service import BillingService
from axora.payments.fedapay import FedaPayProvider
from axora.payments.interface import CheckoutSession, PaymentNotification
from axora.payments.models import payments_table
from axora.payments.service import PaymentService, PaymentsNotConfigured


class FakeProvider:
    name = "fedapay"

    def __init__(self) -> None:
        self.checkouts = []

    async def create_checkout(self, **kwargs) -> CheckoutSession:
        self.checkouts.append(kwargs)
        return CheckoutSession(url="https://checkout.example/pay/tok123", provider_ref="txn-42")

    def parse_notification(self, headers, raw_body):
        return PaymentNotification(
            provider_ref="txn-42", event_name="transaction.approved",
            approved=True, raw={},
        )


@pytest_asyncio.fixture
async def control_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/control.db", echo=False)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        for t in (subscriptions_table, credit_ledger_table, usage_events_table, payments_table):
            await conn.run_sync(lambda c, tbl=t: tbl.create(c, checkfirst=True))
    yield session_factory, engine
    await engine.dispose()


def make_service(session_factory, engine, provider=None):
    billing = BillingService(session_factory, engine=engine)
    return PaymentService(
        session_factory=session_factory,
        engine=engine,
        billing=billing,
        provider_override={"fedapay": provider or FakeProvider()},
    ), billing


@pytest.mark.asyncio
async def test_checkout_creates_pending_payment(control_db, monkeypatch):
    session_factory, engine = control_db
    monkeypatch.setattr("axora.payments.service.settings.PAYMENT_PROVIDER", "fedapay")
    monkeypatch.setattr("axora.payments.service.settings.PAYMENT_PUBLIC_URL", "https://app.test")
    provider = FakeProvider()
    svc, _ = make_service(session_factory, engine, provider)

    result = await svc.create_checkout("acc-1", "a@b.c", "starter")
    assert result["checkout_url"].startswith("https://checkout.example")
    assert result["reference"]
    assert provider.checkouts[0]["amount"] == 5000
    assert provider.checkouts[0]["currency"] == "MGA"
    assert "Starter" in provider.checkouts[0]["description"]

    status = await svc.payment_status(result["reference"], "acc-1")
    assert status["status"] == "pending"
    assert status["provider_ref"] == "txn-42"


@pytest.mark.asyncio
async def test_webhook_credits_once_idempotent(control_db, monkeypatch):
    session_factory, engine = control_db
    monkeypatch.setattr("axora.payments.service.settings.PAYMENT_PROVIDER", "fedapay")
    provider = FakeProvider()
    svc, billing = make_service(session_factory, engine, provider)

    checkout = await svc.create_checkout("acc-1", "a@b.c", "pro")

    out1 = await svc.handle_webhook("fedapay", {}, b"{}")
    assert out1["handled"] is True and out1["status"] == "paid"
    assert await billing.balance("acc-1") == 6000

    # Duplicate delivery → no double credit
    out2 = await svc.handle_webhook("fedapay", {}, b"{}")
    assert out2.get("duplicate") is True
    assert await billing.balance("acc-1") == 6000

    # Ledger entry traces back to the payment reference
    ledger = await billing.ledger_history("acc-1")
    assert ledger[0]["reason"] == "payment" and ledger[0]["ref_id"] == checkout["reference"]


@pytest.mark.asyncio
async def test_webhook_unknown_ref_ignored(control_db, monkeypatch):
    session_factory, engine = control_db
    monkeypatch.setattr("axora.payments.service.settings.PAYMENT_PROVIDER", "fedapay")

    class UnknownProvider(FakeProvider):
        def parse_notification(self, headers, raw_body):
            return PaymentNotification(provider_ref="nope", event_name="transaction.approved", approved=True)

    svc, billing = make_service(session_factory, engine, UnknownProvider())
    out = await svc.handle_webhook("fedapay", {}, b"{}")
    assert out["handled"] is False
    assert await billing.balance("acc-x") == 0


@pytest.mark.asyncio
async def test_payments_not_configured(control_db, monkeypatch):
    session_factory, engine = control_db
    monkeypatch.setattr("axora.payments.service.settings.PAYMENT_PROVIDER", "none")
    svc, _ = make_service(session_factory, engine)
    with pytest.raises(PaymentsNotConfigured):
        await svc.create_checkout("acc-1", None, "starter")


def test_fedapay_signature_verification():
    secret = "whsec_test"
    provider = FedaPayProvider(secret_key="sk", webhook_secret=secret, environment="sandbox")
    body = json.dumps({"name": "transaction.approved", "entity": {"id": 123}}).encode()
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {"x-fedapay-signature": f"t={ts},s={sig}"}

    notif = provider.parse_notification(headers, body)
    assert notif is not None
    assert notif.provider_ref == "123"
    assert notif.approved is True

    # Bad signature rejected
    bad = {"x-fedapay-signature": f"t={ts},s={'0' * 64}"}
    assert provider.parse_notification(bad, body) is None

    # Stale timestamp rejected (>5 min)
    old = int(time.time()) - 600
    sig2 = hmac.new(secret.encode(), f"{old}.".encode() + body, hashlib.sha256).hexdigest()
    assert provider.parse_notification({"x-fedapay-signature": f"t={old},s={sig2}"}, body) is None

    # Informational event → approved=None
    body2 = json.dumps({"name": "transaction.created", "entity": {"id": 9}}).encode()
    ts2 = int(time.time())
    sig3 = hmac.new(secret.encode(), f"{ts2}.".encode() + body2, hashlib.sha256).hexdigest()
    notif2 = provider.parse_notification({"x-fedapay-signature": f"t={ts2},s={sig3}"}, body2)
    assert notif2 is not None and notif2.approved is None
