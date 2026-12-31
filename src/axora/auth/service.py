"""Auth service: accounts on the control-plane database.

`IdentityProvider` is the port other modules code against; swapping in
a remote IdP later means implementing the same methods over HTTP.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Protocol

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, Text, select
from sqlalchemy.ext.asyncio import AsyncSession

from axora.auth.security import hash_password, verify_password
from axora.platform.control_db import ControlSessionLocal

metadata = MetaData()

accounts_table = Table(
    "accounts",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("email", String(320), nullable=False, unique=True),
    Column("password_hash", String(512), nullable=False),
    Column("display_name", String(200), nullable=True),
    Column("role", String(20), nullable=False, default="client"),
    Column("tenant_db_url", String(500), nullable=True),
    Column("manifest_path", String(500), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("disabled_at", DateTime(timezone=True), nullable=True),
)

# Liaisons OAuth (provider + subject → account). Un compte peut avoir
# plusieurs identités (Google + email/mot de passe…).
oauth_identities_table = Table(
    "oauth_identities",
    metadata,
    Column("provider", String(40), primary_key=True),
    Column("provider_sub", String(255), primary_key=True),
    Column("account_id", String(36), nullable=False),
    Column("email", String(320), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

# Audit trail des actions backoffice (crédit, plan, désactivation, rôle…).
admin_audit_log_table = Table(
    "admin_audit_log",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("admin_id", String(36), nullable=False, index=True),
    Column("admin_email", String(320), nullable=False),
    Column("action", String(40), nullable=False),
    Column("target_type", String(40), nullable=False),  # account|org|project|payment
    Column("target_id", String(64), nullable=True),
    Column("detail", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


def platform_admin_emails() -> set[str]:
    """Emails promus role=admin via ADMIN_EMAILS (bootstrap plateforme)."""
    from axora.config import settings

    return {
        e.strip().lower()
        for e in (settings.ADMIN_EMAILS or "").split(",")
        if e.strip()
    }


class Account:
    """Lightweight account DTO (decoupled from the ORM row)."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.id: str = row["id"]
        self.email: str = row["email"]
        self.display_name: str | None = row.get("display_name")
        self.role: str = row.get("role") or "client"
        self.tenant_db_url: str | None = row.get("tenant_db_url")
        self.manifest_path: str | None = row.get("manifest_path")
        self.created_at = row.get("created_at")
        self.disabled_at = row.get("disabled_at")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_active(self) -> bool:
        return self.disabled_at is None


class IdentityProvider(Protocol):
    """Port: identity operations other modules depend on."""

    async def signup(self, email: str, password: str, display_name: str | None = None) -> Account: ...
    async def authenticate(self, email: str, password: str) -> Account | None: ...
    async def get_account(self, account_id: str) -> Account | None: ...
    async def set_tenant(self, account_id: str, tenant_db_url: str, manifest_path: str) -> None: ...


class AuthService:
    """Control-plane identity service (SQLite/Postgres agnostic)."""

    def __init__(self, session_factory=ControlSessionLocal, engine=None) -> None:
        self._session_factory = session_factory
        self._engine = engine

    async def ensure_schema(self) -> None:
        from axora.platform.control_db import engine as default_engine

        target = self._engine or default_engine
        async with target.begin() as conn:
            await conn.run_sync(lambda c: accounts_table.create(c, checkfirst=True))
            await conn.run_sync(lambda c: oauth_identities_table.create(c, checkfirst=True))
            await conn.run_sync(lambda c: admin_audit_log_table.create(c, checkfirst=True))

    async def signup(self, email: str, password: str, display_name: str | None = None) -> Account:
        email = email.strip().lower()
        async with self._session_factory() as session:
            existing = (
                await session.execute(select(accounts_table.c.id).where(accounts_table.c.email == email))
            ).first()
            if existing:
                raise ValueError("Un compte existe déjà avec cet email.")
            account_id = str(uuid.uuid4())
            await session.execute(
                accounts_table.insert().values(
                    id=account_id,
                    email=email,
                    password_hash=hash_password(password),
                    display_name=display_name,
                    role="admin" if email in platform_admin_emails() else "client",
                    created_at=datetime.now(timezone.utc),
                )
            )
            await session.commit()
        account = await self.get_account(account_id)
        assert account is not None
        return account

    async def oauth_login_or_signup(
        self, provider: str, subject: str, email: str, display_name: str | None,
        email_verified: bool = True,
    ) -> Account:
        """Find-or-create an account from an OAuth identity.

        - Identité connue → compte existant.
        - Email déjà utilisé par un compte local → on lie l'identité OAuth
          à ce compte (le provider a vérifié l'email).
        - Sinon → nouveau compte sans mot de passe (hash inutilisable).
        """
        email = email.strip().lower()
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(accounts_table)
                    .select_from(
                        oauth_identities_table.join(
                            accounts_table,
                            oauth_identities_table.c.account_id == accounts_table.c.id,
                        )
                    )
                    .where(
                        oauth_identities_table.c.provider == provider,
                        oauth_identities_table.c.provider_sub == subject,
                    )
                )
            ).mappings().first()
            if row is not None:
                return await self._promote_platform_admin(Account(dict(row)))

            existing = (
                await session.execute(
                    select(accounts_table.c.id).where(accounts_table.c.email == email)
                )
            ).first()
            if existing and not email_verified:
                raise ValueError(
                    "Cette adresse email est déjà associée à un compte Axora."
                )
            account_id = existing[0] if existing else str(uuid.uuid4())
            if not existing:
                await session.execute(
                    accounts_table.insert().values(
                        id=account_id,
                        email=email,
                        # Hash inutilisable : pas de login mot de passe pour
                        # un compte purement OAuth (verify_password → False).
                        password_hash="!oauth$0$0$0",
                        display_name=display_name,
                        role="admin" if email in platform_admin_emails() else "client",
                        created_at=datetime.now(timezone.utc),
                    )
                )
            await session.execute(
                oauth_identities_table.insert().values(
                    provider=provider,
                    provider_sub=subject,
                    account_id=account_id,
                    email=email,
                    created_at=datetime.now(timezone.utc),
                )
            )
            await session.commit()
        account = await self.get_account(account_id)
        assert account is not None
        return await self._promote_platform_admin(account)

    async def authenticate(self, email: str, password: str) -> Account | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(select(accounts_table).where(accounts_table.c.email == email.strip().lower()))
            ).mappings().first()
        if row is None or not verify_password(password, row["password_hash"]):
            return None
        account = Account(dict(row))
        return await self._promote_platform_admin(account)

    async def _promote_platform_admin(self, account: Account) -> Account:
        """Un email listé dans ADMIN_EMAILS obtient role=admin au login —
        couvre les comptes créés avant l'ajout de la variable."""
        if account.is_admin or account.email.lower() not in platform_admin_emails():
            return account
        await self.set_role(account.id, "admin")
        account.role = "admin"
        return account

    async def get_account(self, account_id: str) -> Account | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(select(accounts_table).where(accounts_table.c.id == account_id))
            ).mappings().first()
        return Account(dict(row)) if row else None

    async def set_tenant(self, account_id: str, tenant_db_url: str, manifest_path: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                accounts_table.update()
                .where(accounts_table.c.id == account_id)
                .values(tenant_db_url=tenant_db_url, manifest_path=manifest_path)
            )
            await session.commit()

    async def list_accounts(self) -> list[Account]:
        async with self._session_factory() as session:
            rows = (await session.execute(select(accounts_table))).mappings().all()
        return [Account(dict(r)) for r in rows]

    async def set_role(self, account_id: str, role: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                accounts_table.update()
                .where(accounts_table.c.id == account_id)
                .values(role=role)
            )
            await session.commit()

    async def set_disabled(self, account_id: str, disabled: bool) -> None:
        async with self._session_factory() as session:
            await session.execute(
                accounts_table.update()
                .where(accounts_table.c.id == account_id)
                .values(disabled_at=datetime.now(timezone.utc) if disabled else None)
            )
            await session.commit()

    async def audit(
        self,
        admin: Account,
        action: str,
        target_type: str,
        target_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            await session.execute(
                admin_audit_log_table.insert().values(
                    admin_id=admin.id,
                    admin_email=admin.email,
                    action=action,
                    target_type=target_type,
                    target_id=target_id,
                    detail=detail,
                    created_at=datetime.now(timezone.utc),
                )
            )
            await session.commit()

    async def audit_history(self, limit: int = 100) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(admin_audit_log_table)
                    .order_by(admin_audit_log_table.c.id.desc())
                    .limit(limit)
                )
            ).mappings().all()
        return [
            {
                "id": r["id"],
                "admin_email": r["admin_email"],
                "action": r["action"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "detail": r["detail"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in rows
        ]
