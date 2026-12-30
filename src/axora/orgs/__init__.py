"""AX-14 — Organizational workspaces.

Control-plane tables: an account belongs to ONE organization; each
project is an isolated data workspace (own DB + manifest + axora_*
tables). Personal accounts migrate to an implicit 1-member org with a
single "Espace principal" project — zero behaviour change for solos.
"""
