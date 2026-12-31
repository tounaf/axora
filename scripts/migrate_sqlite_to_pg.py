#!/usr/bin/env python3
"""One-shot migration: control plane SQLite -> PostgreSQL.

Usage:
    python scripts/migrate_sqlite_to_pg.py \
        --sqlite data/control.db \
        --pg postgresql://postgres:postgres@127.0.0.1:5431/axora_control

Prerequisite: target schema must already exist (boot the app once with the
postgres CONTROL_PLANE_DATABASE_URL — startup creates all tables).
Idempotent per row via ON CONFLICT DO NOTHING on primary keys is NOT used:
the script refuses to run if any target table is non-empty.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime

import psycopg

# FK-safe insertion order (parents first).
TABLES = [
    "accounts",
    "oauth_identities",
    "organizations",
    "organization_members",
    "projects",
    "project_members",
    "org_invites",
    "subscriptions",
    "credit_ledger",
    "usage_events",
    "payments",
    "plan_limits",
    "llm_credentials",
    "admin_audit_log",
]


def _coerce(value, decltype: str):
    if value is None:
        return None
    if "DATETIME" in decltype.upper() and isinstance(value, str):
        return datetime.fromisoformat(value.replace(" ", "T"))
    return value


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite", required=True)
    ap.add_argument("--pg", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    src = sqlite3.connect(args.sqlite)
    src.row_factory = sqlite3.Row

    with psycopg.connect(args.pg, autocommit=False) as dst:
        with dst.cursor() as cur:
            # Safety: refuse to write into non-empty tables.
            for table in TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                if cur.fetchone()[0]:
                    print(f"REFUS: table {table} non vide dans Postgres — abort.")
                    return 1

            total = 0
            for table in TABLES:
                info = src.execute(f"PRAGMA table_info({table})").fetchall()
                cols = [r["name"] for r in info]
                decl = {r["name"]: (r["type"] or "") for r in info}
                rows = src.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
                if not rows:
                    print(f"  {table}: 0 ligne")
                    continue
                placeholders = ", ".join(["%s"] * len(cols))
                sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
                data = [
                    tuple(_coerce(r[c], decl[c]) for c in cols) for r in rows
                ]
                if args.dry_run:
                    print(f"  {table}: {len(rows)} ligne(s) [dry-run]")
                else:
                    cur.executemany(sql, data)
                    print(f"  {table}: {len(rows)} ligne(s)")
                total += len(rows)
            if not args.dry_run:
                dst.commit()
        print(f"Migration terminée : {total} lignes copiées.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
