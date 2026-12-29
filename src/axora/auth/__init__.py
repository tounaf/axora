"""Identity & access module (AX-12 P0).

Port `IdentityProvider` is the stable contract other modules use;
the SQLAlchemy implementation lives in `service.py`. JWT/HMAC and
password hashing are stdlib-only (no external deps).
"""
