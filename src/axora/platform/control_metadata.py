"""MetaData unifié du control plane — pour Alembic (autogenerate/migrations).

Chaque module possède son propre MetaData (volontaire : séparation des
domaines). Ce module fusionne les 14 tables dans une seule MetaData sans
dupliquer les définitions — utilisée uniquement par alembic/env.py.
"""

from __future__ import annotations

from sqlalchemy import MetaData

from axora.auth.service import (
    accounts_table,
    admin_audit_log_table,
    oauth_identities_table,
)
from axora.billing.models import (
    credit_ledger_table,
    plan_limits_table,
    subscriptions_table,
    usage_events_table,
)
from axora.llm.credentials import llm_credentials_table
from axora.orgs.models import (
    org_invites_table,
    organization_members_table,
    organizations_table,
    project_members_table,
    projects_table,
)
from axora.payments.models import payments_table

CONTROL_TABLES = [
    accounts_table,
    oauth_identities_table,
    admin_audit_log_table,
    subscriptions_table,
    credit_ledger_table,
    usage_events_table,
    plan_limits_table,
    organizations_table,
    organization_members_table,
    projects_table,
    project_members_table,
    org_invites_table,
    payments_table,
    llm_credentials_table,
]

control_metadata = MetaData()
for _table in CONTROL_TABLES:
    _table.to_metadata(control_metadata)
