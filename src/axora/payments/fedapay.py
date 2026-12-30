"""FedaPay provider — Mobile Money (Madagascar).

Flow: POST /v1/transactions → POST /v1/transactions/{id}/token →
redirect user to the returned checkout URL.

Webhook: `X-FEDAPAY-SIGNATURE: t=<ts>,s=<hmac>` where
hmac = HMAC_SHA256(secret, "{t}.{raw_body}") — mirrors the official
PHP/Node SDKs (scheme "s", 5-min tolerance).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

import httpx

from axora.payments.interface import CheckoutSession, PaymentNotification

logger = logging.getLogger("axora.payments.fedapay")

_SANDBOX_API = "https://sandbox-api.fedapay.com"
_LIVE_API = "https://api.fedapay.com"
_SIGNATURE_TOLERANCE = 300

# Events that mean "money received" / "payment dead".
_APPROVED_EVENTS = {"transaction.approved"}
_FAILED_EVENTS = {"transaction.declined", "transaction.canceled"}


class FedaPayError(Exception):
    pass


class FedaPayProvider:
    name = "fedapay"

    def __init__(
        self,
        secret_key: str,
        webhook_secret: str,
        environment: str = "sandbox",
        timeout: float = 15.0,
    ) -> None:
        if not secret_key:
            raise FedaPayError("FEDAPAY_SECRET_KEY manquant")
        self._secret_key = secret_key
        self._webhook_secret = webhook_secret
        self._base = _LIVE_API if environment == "live" else _SANDBOX_API
        self._timeout = timeout

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base,
            headers={"Authorization": f"Bearer {self._secret_key}"},
            timeout=self._timeout,
        )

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
        payload: dict = {
            "description": description[:250],
            "amount": int(amount),
            "currency": {"iso": currency},
            "callback_url": success_url,
            "custom_metadata": {"reference": reference},
        }
        if customer_email:
            payload["customer"] = {
                "email": customer_email,
                "firstname": customer_firstname or "Client",
            }
        async with self._client() as client:
            resp = await client.post("/v1/transactions", json=payload)
            if resp.status_code >= 400:
                raise FedaPayError(f"transaction create {resp.status_code}: {resp.text[:300]}")
            txn = resp.json().get("v1/transactions", [{}])[0] if "v1/transactions" in resp.json() else resp.json()
            txn_id = txn.get("id") or txn.get("transaction", {}).get("id")
            if not txn_id:
                # FedaPay may return a bare object
                txn_id = resp.json().get("id")
            if not txn_id:
                raise FedaPayError(f"transaction id missing: {resp.text[:300]}")

            tok = await client.post(f"/v1/transactions/{txn_id}/token", json={})
            if tok.status_code >= 400:
                raise FedaPayError(f"token {tok.status_code}: {tok.text[:300]}")
            tok_data = tok.json()
            url = tok_data.get("url") or (
                f"https://checkout.fedapay.com/pay/{tok_data.get('token')}"
                if tok_data.get("token") else None
            )
            if not url:
                raise FedaPayError(f"checkout url missing: {tok.text[:300]}")
            return CheckoutSession(url=url, provider_ref=str(txn_id))

    def parse_notification(
        self, headers: dict[str, str], raw_body: bytes
    ) -> PaymentNotification | None:
        if not self._webhook_secret:
            logger.warning("fedapay: webhook secret not configured — rejecting event")
            return None
        sig_header = headers.get("x-fedapay-signature") or headers.get("X-FEDAPAY-SIGNATURE")
        if not sig_header or not self._verify_signature(raw_body, sig_header):
            return None
        try:
            event = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError):
            return None

        name = event.get("name") or event.get("type") or ""
        entity = event.get("entity") or {}
        ref = entity.get("id") or entity.get("transaction_id")
        if ref is None:
            return None
        if name in _APPROVED_EVENTS:
            approved = True
        elif name in _FAILED_EVENTS:
            approved = False
        else:
            approved = None
        return PaymentNotification(
            provider_ref=str(ref),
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
            elif key.strip() == "s":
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
