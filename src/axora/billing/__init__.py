"""Billing & credits module (AX-12 P1).

Port `CreditGate` is the stable contract the agent runtime codes
against; `BillingService` implements it on the control-plane DB.
Payments (P3) will plug in via the `PaymentProvider` port — never
called directly from here.
"""
