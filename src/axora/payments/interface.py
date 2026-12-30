"""PaymentProvider port — the ONLY surface billing/api may use.

Implementations: FedaPayProvider (Mobile Money, Madagascar),
StripeProvider. A future `HttpPaymentProvider` can front an extracted
`axora-payments` service without touching callers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class CheckoutSession:
    """Result of create_checkout: where to send the user + PSP reference."""

    url: str
    provider_ref: str


@dataclass
class PaymentNotification:
    """Normalized webhook event.

    `approved` is True/False for terminal states, None for informational
    events (created, updated) that must not change payment status.
    """

    provider_ref: str
    event_name: str
    approved: bool | None
    raw: dict[str, Any] = field(default_factory=dict)


class PaymentProvider(Protocol):
    name: str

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
    ) -> CheckoutSession: ...

    def parse_notification(
        self, headers: dict[str, str], raw_body: bytes
    ) -> PaymentNotification | None:
        """Verify signature + normalize. None → invalid signature (HTTP 400)."""
        ...
