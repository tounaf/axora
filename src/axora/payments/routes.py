"""Payment HTTP endpoints (AX-12 P3).

`/account/packs` + `/account/checkout` + `/payments/{ref}` : client-side,
auth required. `/payments/webhook/{provider}` : PSP callback, NO auth —
trust comes from the signature verification inside the provider.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from axora.auth.deps import current_account
from axora.auth.service import Account
from axora.payments.service import PaymentsNotConfigured, payment_service

logger = logging.getLogger("axora.payments.routes")

router = APIRouter(tags=["Payments"])


class CheckoutRequest(BaseModel):
    pack_id: str = Field(min_length=1, max_length=40)


@router.get("/account/packs")
async def list_packs(account: Account = Depends(current_account)) -> dict:
    providers = payment_service.configured_providers()
    return {
        "packs": payment_service.packs(),
        "provider": providers[0] if providers else None,
        "payments_enabled": bool(providers),
    }


@router.post("/account/checkout")
async def create_checkout(
    payload: CheckoutRequest, account: Account = Depends(current_account)
) -> dict:
    try:
        return await payment_service.create_checkout(
            account_id=account.id,
            customer_email=account.email,
            customer_firstname=account.display_name,
            pack_id=payload.pack_id,
        )
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except PaymentsNotConfigured as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except Exception:
        logger.exception("checkout failed for account %s", account.id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Le prestataire de paiement est injoignable. Réessayez.",
        )


@router.get("/payments/{reference}")
async def payment_status(reference: str, account: Account = Depends(current_account)) -> dict:
    row = await payment_service.payment_status(reference, account.id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Paiement introuvable.")
    return {
        "reference": row["id"],
        "status": row["status"],
        "credits": row["credits"],
        "amount": row["amount"],
        "currency": row["currency"],
        "pack_id": row["pack_id"],
        "paid_at": row["paid_at"].isoformat() if row["paid_at"] else None,
    }


@router.post("/payments/webhook/{provider}")
async def payment_webhook(provider: str, request: Request) -> dict:
    """PSP callback — public endpoint, authenticated by signature only."""
    raw_body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        return await payment_service.handle_webhook(provider, headers, raw_body)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except PaymentsNotConfigured as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
