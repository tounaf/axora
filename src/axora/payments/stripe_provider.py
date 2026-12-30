"""Stripe provider — Checkout Sessions + webhook signature.

Note: Stripe does not settle in MGA for most accounts — use this for
USD/EUR billing or when the merchant account supports the currency.
FedaPay remains the primary provider for Madagascar Mobile Money.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

import httpx

from axora.payments.interface import CheckoutSession, PaymentNotification

logger = logging.getLogger("axora.payments.stripe")

_API = "https://api.stripe.com"
_SIGNATURE_TOLERANCE = 300

_APPROVED_EVENTS = {"checkout.session.completed", "payment_intent.succeeded"}
_FAILED_EVENTS = {"checkout.session.expired", "payment_intent.payment_failed"}


class StripeError(Exception):
    pass


class StripeProvider:
    name = "stripe"

    def __init__(self, secret_key: str, webhook_secret: str, timeout: float = 15.0) -> None:
        if not secret_key:
            raise StripeError("STRIPE_SECRET_KEY manquant")
        self._secret_key = secret_key
        self._webhook_secret = webhook_secret
        self._timeout = timeout

    async def create_checkout(
        self,
        *,
        reference: str,
        description: str,
        amount: int,
        currency: str,
        customer_email: str | None,
        success_url: str,
        cancel_url: str,
        customer_firstname: str | None = None,
    ) -> CheckoutSession:
        # Stripe expects the smallest currency unit. `amount` arrives in
        # major units; zero-decimal currencies (XOF, JPY…) stay as-is.
        _ZERO_DECIMAL = {
            "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA",
            "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
        }
        exponent = 0 if currency.upper() in _ZERO_DECIMAL else 2
        minor_amount = int(round(int(amount) * (10 ** exponent)))
        data = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": reference,
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": currency.lower(),
            "line_items[0][price_data][unit_amount]": str(minor_amount),
            "line_items[0][price_data][product_data][name]": description[:250],
            "metadata[reference]": reference,
        }
        if customer_email:
            data["customer_email"] = customer_email
        async with httpx.AsyncClient(
            base_url=_API,
            auth=(self._secret_key, ""),
            timeout=self._timeout,
        ) as client:
            resp = await client.post("/v1/checkout/sessions", data=data)
            if resp.status_code >= 400:
                raise StripeError(f"checkout session {resp.status_code}: {resp.text[:300]}")
            session = resp.json()
            return CheckoutSession(url=session["url"], provider_ref=session["id"])

    def parse_notification(
        self, headers: dict[str, str], raw_body: bytes
    ) -> PaymentNotification | None:
        sig_header = headers.get("stripe-signature") or headers.get("Stripe-Signature")
        if not sig_header or not self._webhook_secret:
            return None
        if not self._verify_signature(raw_body, sig_header):
            return None
        try:
            event = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError):
            return None

        name = event.get("type", "")
        obj = (event.get("data") or {}).get("object") or {}
        ref = obj.get("id")
        # For checkout.session.completed the payment ref is the session id —
        # but our payments.provider_ref stores the session id, so it matches.
        metadata_ref = obj.get("metadata", {}).get("reference")
        if name in _APPROVED_EVENTS:
            approved = True
        elif name in _FAILED_EVENTS:
            approved = False
        else:
            approved = None
        return PaymentNotification(
            provider_ref=str(ref or metadata_ref or ""),
            event_name=name,
            approved=approved,
            raw=event,
        )

    def _verify_signature(self, raw_body: bytes, header: str) -> bool:
        timestamp = None
        signatures: list[str] = []
        for item in header.split(","):
            key, _, value = item.partition("=")
            if key.strip() == "t":
                try:
                    timestamp = int(value.strip())
                except ValueError:
                    return False
            elif key.strip() == "v1":
                signatures.append(value.strip())
        if timestamp is None or not signatures:
            return False
        if abs(time.time() - timestamp) > _SIGNATURE_TOLERANCE:
            return False
        signed = f"{timestamp}.".encode() + raw_body
        expected = hmac.new(
            self._webhook_secret.encode(), signed, hashlib.sha256
        ).hexdigest()
        return any(hmac.compare_digest(expected, sig) for sig in signatures)
