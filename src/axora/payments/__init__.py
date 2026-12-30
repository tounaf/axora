"""AX-12 P3 — Payments module.

Extractable service boundary: `billing` and `api` only talk to
`PaymentService` / the `PaymentProvider` port — never to a PSP SDK
directly. Swapping FedaPay for Stripe (or a future HTTP billing
service) means implementing the port, nothing else.
"""
